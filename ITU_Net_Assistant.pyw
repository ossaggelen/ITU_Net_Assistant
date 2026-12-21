import subprocess
import time
import socket
import os
import json
import threading
import logging
import sys
import ctypes
import struct
import atexit
from uuid import UUID
from ctypes import wintypes
from enum import Enum
from logging.handlers import RotatingFileHandler
import customtkinter as ctk
from PIL import Image, ImageDraw, ImageTk
import pystray
from pystray import MenuItem as item

APP_VERSION = "2026.12.21.1"

# ==============================================================================
# 0. CUSTOMTKINTER IDLE TIMER TAMING
# CustomTkinter, pencere gizliyken bile iki sonsuz zamanlayıcı çalıştırır:
#   - AppearanceModeTracker: 30 ms'de bir sistem temasını yoklar (~33 uyanma/sn)
#   - ScalingTracker       : 100 ms'de bir monitör DPI'ını yoklar (~10 uyanma/sn)
# Tema sabit 'dark' olduğu için ilki tamamen gereksiz; DPI kontrolü ise sadece
# pencere görünürken anlamlı. Bu yama tepside beklerken CPU uyanmalarını sıfırlar.
# ==============================================================================
CTK_DPI_POLL_MS = 500

def _tame_ctk_timers():
    try:
        from customtkinter.windows.widgets.appearance_mode.appearance_mode_tracker import AppearanceModeTracker
        from customtkinter.windows.widgets.scaling.scaling_tracker import ScalingTracker
    except Exception:
        return
    try:
        # Döngüyü yeniden zamanlamayan boş update (update_loop_running True kalır -> yeni döngü kurulmaz)
        AppearanceModeTracker.update = classmethod(lambda cls: None)
    except Exception:
        pass
    try:
        _orig_check = ScalingTracker.check_dpi_scaling.__func__

        def _gated_check(cls):
            visible = False
            for win in list(cls.window_widgets_dict):
                try:
                    if win.winfo_exists() and win.state() == "normal":
                        visible = True
                        break
                except Exception:
                    pass
            if not visible:
                # Görünür pencere yok -> döngüyü durdur; pencere açılınca yeniden başlatılır
                cls.update_loop_running = False
                return
            _orig_check(cls)

        ScalingTracker.check_dpi_scaling = classmethod(_gated_check)
        ScalingTracker.update_loop_interval = CTK_DPI_POLL_MS
    except Exception:
        pass

def _resume_ctk_dpi_watch(window):
    """Pencere tekrar görünür olduğunda DPI izleme döngüsünü (tek kopya) yeniden başlatır."""
    try:
        from customtkinter.windows.widgets.scaling.scaling_tracker import ScalingTracker
        if not ScalingTracker.update_loop_running:
            ScalingTracker.update_loop_running = True
            window.after(CTK_DPI_POLL_MS, ScalingTracker.check_dpi_scaling)
    except Exception:
        pass

_tame_ctk_timers()

# ==============================================================================
# 1. WINDOWS IDENTITY
# ==============================================================================
WM_SETICON = 0x80
ICON_SMALL  = 0
ICON_BIG    = 1
CREATE_NO_WINDOW = 0x08000000

try:
    myappid = 'itu.ossaggelen.netassistant.final'
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(myappid)
except Exception:
    pass

if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(sys.argv[0]))

def find_asset(filename):
    """
    Asset dosyalarini sirasiyla:
    1. PyInstaller onefile temp dizininde (sys._MEIPASS)
    2. Exe'nin veya script'in calistigi klasorde (BASE_DIR)
    3. Exe dist klasorundeyse bir ust proje klasorunde (os.path.dirname(BASE_DIR))
    arar.
    """
    candidates = []
    if hasattr(sys, '_MEIPASS'):
        candidates.append(sys._MEIPASS)
    candidates.append(BASE_DIR)
    candidates.append(os.path.dirname(BASE_DIR))

    for d in candidates:
        if d:
            path = os.path.join(d, filename)
            if os.path.exists(path):
                return os.path.abspath(path)
    return os.path.join(BASE_DIR, filename)

ICON_ICO_PATH = find_asset("icon.ico")
SETTINGS_FILE = os.path.join(BASE_DIR, "settings.json")
LOG_PATH      = os.path.join(BASE_DIR, "ITU_Net_Assistant.log")

# ==============================================================================
# 1.1 LOGGING
# Temiz, insan tarafindan okunabilir, sadece gercek olaylarda yazan logger.
# ==============================================================================
LOG_FORMAT         = "[%(asctime)s] %(levelname)s: %(message)s"
LOG_DATE_FORMAT    = "%Y-%m-%d %H:%M:%S"
LOG_BACKUP_COUNT   = 3
DEFAULT_LOG_MAX_MB = 10

def setup_logging(max_mb=DEFAULT_LOG_MAX_MB):
    try:
        max_bytes = int(max_mb) * 1024 * 1024
    except (TypeError, ValueError):
        max_bytes = DEFAULT_LOG_MAX_MB * 1024 * 1024

    root = logging.getLogger()
    for h in root.handlers[:]:
        root.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass
    try:
        handler = RotatingFileHandler(
            LOG_PATH, maxBytes=max_bytes, backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
        )
    except OSError:
        handler = logging.NullHandler()
    handler.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT))
    root.addHandler(handler)
    # Varsayilan log seviyesi INFO: stabil durumda gereksiz ping/hotspot spam'i yapmaz
    root.setLevel(logging.INFO)
    for noisy in ("PIL", "pystray", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

def _log_unhandled(exc_type, exc_value, exc_tb):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_tb)
        return
    logging.critical("Beklenmeyen ana iş parçacığı hatası:", exc_info=(exc_type, exc_value, exc_tb))

def _log_thread_exception(args):
    if args.exc_type is SystemExit:
        return
    name = args.thread.name if args.thread else "?"
    logging.critical(
        f"İş parçacığında beklenmeyen hata ('{name}'):",
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )

sys.excepthook       = _log_unhandled
threading.excepthook = _log_thread_exception

def _one_line(text, limit=1000):
    """Cok satirli komut ciktilarini tek log satirina indirger."""
    if text is None:
        return ""
    if isinstance(text, bytes):
        text = text.decode("oem", errors="replace")
    s = " | ".join(line.strip() for line in str(text).splitlines() if line.strip())
    if len(s) > limit:
        s = s[:limit] + "..."
    return s

def run_cmd(args, timeout, label=None):
    """Gizli pencereyle komut calistirir; yalnizca hata durumunda log yazar."""
    label = label or args[0]
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 0
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, encoding="oem", errors="replace",
            timeout=timeout, startupinfo=startupinfo, creationflags=CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        logging.error(f"Komut zaman aşımına uğradı ({timeout}s): {label}")
        raise
    except OSError as e:
        logging.error(f"Komut başlatılamadı ({label}): {e}")
        raise
    if result.returncode != 0:
        err = _one_line(result.stderr or result.stdout)
        logging.warning(f"Komut hata döndürdü ({label}, kod={result.returncode}): {err}")
    return result

# ==============================================================================
def run_network_recovery(adapter, *, hotspot):
    # Use the resource bundled with this build. Only typed IDs enter the command.
    guid = UUID(adapter["guid"])
    index = int(adapter["if_index"])
    if not guid.int or index <= 0:
        raise ValueError("Geçersiz adaptör kimliği")
    with open(os.path.join(os.path.dirname(__file__), "network_recovery.ps1"), encoding="utf-8") as source:
        script = source.read()
    action = f"Invoke-StaleShareRepair '{guid}'" if hotspot else f"Invoke-EthernetRenew '{guid}' {index}"
    return run_cmd(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script + "\n" + action],
        timeout=110 if hotspot else 25, label="ps-ics-repair" if hotspot else "ps-ethernet-renew",
    )


# 2. STATUS ENUM
# ==============================================================================
class Status(Enum):
    INITIALIZING = "Initializing..."
    ACTIVE       = "Active"
    PASSIVE      = "Passive"
    NO_CABLE     = "Passive (No Cable)"
    RESETTING    = "Resetting..."
    PAUSED       = "Paused"

# ==============================================================================
# 3. SINGLE INSTANCE (MUTEX)
# ==============================================================================
_instance_mutex = None

def check_single_instance():
    global _instance_mutex
    kernel32        = ctypes.windll.kernel32
    _instance_mutex = kernel32.CreateMutexW(
        None, False, "Global\\ITUNetAssistant_ossaggelen_SingleInstance_Mutex"
    )
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        ctypes.windll.user32.MessageBoxW(
            0, "ITU Net Assistant is already running in the background!", "Info", 0x40
        )
        return False
    return True

# ==============================================================================
# 4. ADMIN PRIVILEGE
# ==============================================================================
def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False

if __name__ == "__main__" and not is_admin():
    if getattr(sys, "frozen", False):
        _params = subprocess.list2cmdline(sys.argv[1:])
    else:
        _params = subprocess.list2cmdline(sys.argv)
    _rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, _params, None, 0)
    sys.exit()

# ==============================================================================
# 4.1 HOTSPOT REGISTRY & ADVAPI32 DEFINITIONS
# ==============================================================================
def configure_hotspot_registry():
    """Windows'un cihaz bagli degilken hotspot'u otomatik kapatmasini onler ve Wi-Fi kartinin uykuya girmesini engeller."""
    try:
        import winreg
        key_path = r"SYSTEM\CurrentControlSet\Services\icssvc\Settings"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "PeerlessTimeoutEnabled", 0, winreg.REG_DWORD, 0)
    except Exception:
        pass

    # Realtek Wi-Fi PCIe kartinda PnP guc tasarrufunu devre disi birak (0x100 biti)
    try:
        import winreg
        class_path = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, class_path) as root:
            for i in range(100):
                try:
                    sub = winreg.EnumKey(root, i)
                    sub_path = f"{class_path}\\{sub}"
                    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, sub_path, 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
                        try:
                            desc, _ = winreg.QueryValueEx(k, "DriverDesc")
                            if "Realtek" in desc and ("WiFi" in desc or "Wireless" in desc or "802.11" in desc):
                                try:
                                    pnp, _ = winreg.QueryValueEx(k, "PnPCapabilities")
                                except FileNotFoundError:
                                    pnp = 0
                                if not (pnp & 0x100):
                                    winreg.SetValueEx(k, "PnPCapabilities", 0, winreg.REG_DWORD, pnp | 0x100)
                        except (FileNotFoundError, OSError):
                            pass
                except OSError:
                    break
    except Exception:
        pass

try:
    _advapi32 = ctypes.windll.advapi32
    _advapi32.OpenSCManagerW.restype = wintypes.HANDLE
    _advapi32.OpenSCManagerW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    _advapi32.OpenServiceW.restype = wintypes.HANDLE
    _advapi32.OpenServiceW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD]
    _advapi32.CloseServiceHandle.restype = wintypes.BOOL
    _advapi32.CloseServiceHandle.argtypes = [wintypes.HANDLE]

    class _SERVICE_STATUS(ctypes.Structure):
        _fields_ = [
            ("dwServiceType", wintypes.DWORD),
            ("dwCurrentState", wintypes.DWORD),
            ("dwControlsAccepted", wintypes.DWORD),
            ("dwWin32ExitCode", wintypes.DWORD),
            ("dwServiceSpecificExitCode", wintypes.DWORD),
            ("dwCheckPoint", wintypes.DWORD),
            ("dwWaitHint", wintypes.DWORD),
        ]

    _advapi32.QueryServiceStatus.restype = wintypes.BOOL
    _advapi32.QueryServiceStatus.argtypes = [wintypes.HANDLE, ctypes.POINTER(_SERVICE_STATUS)]
except Exception:
    _advapi32 = None

SC_MANAGER_CONNECT    = 0x0001
SERVICE_QUERY_STATUS  = 0x0004
SERVICE_STOPPED       = 1
SERVICE_START_PENDING = 2
SERVICE_STOP_PENDING  = 3
SERVICE_RUNNING       = 4

def get_service_status(service_name):
    """Windows servisinin (dwCurrentState, dwWin32ExitCode) bilgisini C-API ile (<0.05ms, 0 process) sorgular."""
    if not _advapi32:
        return None
    scm = _advapi32.OpenSCManagerW(None, None, SC_MANAGER_CONNECT)
    if not scm:
        return None
    try:
        svc = _advapi32.OpenServiceW(scm, service_name, SERVICE_QUERY_STATUS)
        if not svc:
            return None
        try:
            status = _SERVICE_STATUS()
            if not _advapi32.QueryServiceStatus(svc, ctypes.byref(status)):
                return None
            return int(status.dwCurrentState), int(status.dwWin32ExitCode)
        finally:
            _advapi32.CloseServiceHandle(svc)
    finally:
        _advapi32.CloseServiceHandle(scm)

def is_service_running(service_name):
    """Windows servisinin RUNNING (4) durumunda olup olmadigini C-API ile (<0.05ms, 0 process) sorgular."""
    st = get_service_status(service_name)
    if st is None:
        return None
    return st[0] == SERVICE_RUNNING

# ==============================================================================
# 4.2 WINDOWS NETWORK IPHLPAPI DEFINITIONS
# ==============================================================================
AF_UNSPEC                 = 0
AF_INET                   = 2
GAA_FLAG_SKIP_ANYCAST     = 0x0002
GAA_FLAG_SKIP_MULTICAST   = 0x0004
GAA_FLAG_SKIP_DNS_SERVER  = 0x0008
GAA_FLAG_INCLUDE_GATEWAYS = 0x0080
ERROR_BUFFER_OVERFLOW     = 111
ERROR_NO_DATA             = 232
IF_TYPE_ETHERNET_CSMACD   = 6
IF_TYPE_IEEE80211         = 71

try:
    _iphlpapi = ctypes.windll.iphlpapi

    class _SOCKET_ADDRESS(ctypes.Structure):
        _fields_ = [
            ("lpSockaddr", ctypes.c_void_p),
            ("iSockaddrLength", ctypes.c_int),
        ]

    class _IP_ADAPTER_UNICAST_ADDRESS(ctypes.Structure):
        pass

    _IP_ADAPTER_UNICAST_ADDRESS._fields_ = [
        ("Length", wintypes.ULONG),
        ("Flags", wintypes.DWORD),
        ("Next", ctypes.POINTER(_IP_ADAPTER_UNICAST_ADDRESS)),
        ("Address", _SOCKET_ADDRESS),
    ]

    class _IP_ADAPTER_ADDRESSES(ctypes.Structure):
        pass

    _IP_ADAPTER_ADDRESSES._fields_ = [
        ("Length", wintypes.ULONG),
        ("IfIndex", wintypes.DWORD),
        ("Next", ctypes.POINTER(_IP_ADAPTER_ADDRESSES)),
        ("AdapterName", ctypes.c_char_p),
        ("FirstUnicastAddress", ctypes.POINTER(_IP_ADAPTER_UNICAST_ADDRESS)),
        ("FirstAnycastAddress", ctypes.c_void_p),
        ("FirstMulticastAddress", ctypes.c_void_p),
        ("FirstDnsServerAddress", ctypes.POINTER(_IP_ADAPTER_UNICAST_ADDRESS)),
        ("DnsSuffix", wintypes.LPWSTR),
        ("Description", wintypes.LPWSTR),
        ("FriendlyName", wintypes.LPWSTR),
        ("PhysicalAddress", ctypes.c_ubyte * 8),
        ("PhysicalAddressLength", wintypes.DWORD),
        ("Flags", wintypes.DWORD),
        ("Mtu", wintypes.DWORD),
        ("IfType", wintypes.DWORD),
        ("OperStatus", wintypes.DWORD),
        ("Ipv6IfIndex", wintypes.DWORD),
        ("ZoneIndices", wintypes.DWORD * 16),
        ("FirstPrefix", ctypes.c_void_p),
        ("TransmitLinkSpeed", ctypes.c_uint64),
        ("ReceiveLinkSpeed", ctypes.c_uint64),
        ("FirstWinsServerAddress", ctypes.c_void_p),
        ("FirstGatewayAddress", ctypes.POINTER(_IP_ADAPTER_UNICAST_ADDRESS)),
        ("Ipv4Metric", wintypes.ULONG),
        ("Ipv6Metric", wintypes.ULONG),
        ("Luid", ctypes.c_uint64),
        ("Dhcpv4Server", _SOCKET_ADDRESS),
    ]

    class _SOCKADDR_IN(ctypes.Structure):
        _fields_ = [
            ("sin_family", ctypes.c_short),
            ("sin_port", ctypes.c_ushort),
            ("sin_addr", ctypes.c_ubyte * 4),
            ("sin_zero", ctypes.c_char * 8),
        ]

    class _MIB_IPNETROW(ctypes.Structure):
        _fields_ = [
            ("dwIndex", wintypes.DWORD),
            ("dwPhysAddrLen", wintypes.DWORD),
            ("bPhysAddr", ctypes.c_ubyte * 8),
            ("dwAddr", wintypes.DWORD),
            ("dwType", wintypes.DWORD),
        ]

    class _MIB_IPNETTABLE(ctypes.Structure):
        _fields_ = [
            ("dwNumEntries", wintypes.DWORD),
            ("table", _MIB_IPNETROW * 1),
        ]
except Exception:
    _iphlpapi = None

try:
    _iphlpapi_icmp = ctypes.windll.iphlpapi
    _iphlpapi_icmp.IcmpCreateFile.restype  = wintypes.HANDLE
    _iphlpapi_icmp.IcmpCreateFile.argtypes = []
    _iphlpapi_icmp.IcmpCloseHandle.restype  = wintypes.BOOL
    _iphlpapi_icmp.IcmpCloseHandle.argtypes = [wintypes.HANDLE]
    _iphlpapi_icmp.IcmpSendEcho.restype  = wintypes.DWORD
    _iphlpapi_icmp.IcmpSendEcho.argtypes = [
        wintypes.HANDLE, ctypes.c_uint32, ctypes.c_void_p, wintypes.WORD,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
    ]
except Exception:
    _iphlpapi_icmp = None

def icmp_ping(ip, timeout_ms=1000):
    """
    ping.exe süreci başlatmadan IcmpSendEcho C API ile tek ICMP echo gönderir.
    Dönüş: True (yanıt geldi) / False (yanıt yok) / None (API kullanılamıyor).
    """
    if not _iphlpapi_icmp:
        return None
    try:
        addr = struct.unpack("<I", socket.inet_aton(ip))[0]
    except OSError:
        return None
    h = _iphlpapi_icmp.IcmpCreateFile()
    if not h or h == wintypes.HANDLE(-1).value:
        return None
    try:
        payload = ctypes.create_string_buffer(b"ITUNET", 6)
        reply   = ctypes.create_string_buffer(256)
        n = _iphlpapi_icmp.IcmpSendEcho(h, addr, payload, 6, None, reply, ctypes.sizeof(reply), int(timeout_ms))
        if n == 0:
            return False
        status = struct.unpack_from("<I", reply.raw, 4)[0]  # ICMP_ECHO_REPLY.Status (0 = IP_SUCCESS)
        return status == 0
    except Exception:
        return None
    finally:
        _iphlpapi_icmp.IcmpCloseHandle(h)

class _MIB_IFROW(ctypes.Structure):
    _fields_ = [
        ("wszName", wintypes.WCHAR * 256),
        ("dwIndex", wintypes.DWORD),
        ("dwType", wintypes.DWORD),
        ("dwMtu", wintypes.DWORD),
        ("dwSpeed", wintypes.DWORD),
        ("dwPhysAddrLen", wintypes.DWORD),
        ("bPhysAddr", ctypes.c_ubyte * 8),
        ("dwAdminStatus", wintypes.DWORD),
        ("dwOperStatus", wintypes.DWORD),
        ("dwLastChange", wintypes.DWORD),
        ("dwInOctets", wintypes.DWORD),
        ("dwInUcastPkts", wintypes.DWORD),
        ("dwInNUcastPkts", wintypes.DWORD),
        ("dwInDiscards", wintypes.DWORD),
        ("dwInErrors", wintypes.DWORD),
        ("dwInUnknownProtos", wintypes.DWORD),
        ("dwOutOctets", wintypes.DWORD),
        ("dwOutUcastPkts", wintypes.DWORD),
        ("dwOutNUcastPkts", wintypes.DWORD),
        ("dwOutDiscards", wintypes.DWORD),
        ("dwOutErrors", wintypes.DWORD),
        ("dwOutQLen", wintypes.DWORD),
        ("dwDescrLen", wintypes.DWORD),
        ("bDescr", ctypes.c_ubyte * 256),
    ]

def get_hotspot_udp_ports(ip):
    """Hotspot IP'sine veya tüm IPv4 adreslerine bağlı DHCP/DNS portları. Okunamazsa None."""
    if not _iphlpapi:
        return None
    try:
        address = socket.inet_aton(ip)
        size = wintypes.DWORD(4096)
        for _ in range(3):
            buf = ctypes.create_string_buffer(size.value)
            result = _iphlpapi.GetUdpTable(buf, ctypes.byref(size), False)
            if result == 122:  # ERROR_INSUFFICIENT_BUFFER
                continue
            if result != 0:
                return None
            # MIB_UDPTABLE: DWORD satır sayısı, ardından IPv4 ve ağ sıralı port (DWORD).
            count, = struct.unpack_from("<I", buf)
            if 4 + count * 8 > len(buf):
                return None
            return {
                port for local, port in struct.iter_unpack("!4sH2x", buf[4:4 + count * 8])
                if port in (53, 67) and local in (address, b"\0" * 4)
            }
    except (AttributeError, OSError, ValueError):
        return None
    return None

def get_adapter_rx_stats(if_index):
    """
    Adaptörün alınan bayt ve unicast paket sayaçlarını C API (GetIfEntry) ile okur (<0.05ms, 0 process).
    Dönüş: (in_octets: int, in_ucast_pkts: int) veya None.
    """
    if not _iphlpapi or not if_index:
        return None
    try:
        row = _MIB_IFROW()
        row.dwIndex = int(if_index)
        if _iphlpapi.GetIfEntry(ctypes.byref(row)) != 0:
            return None
        return int(row.dwInOctets), int(row.dwInUcastPkts)
    except Exception:
        return None

def get_hotspot_clients_count(prefix="192.168.137."):
    """
    ARP tablosunu doğrudan C API (iphlpapi.GetIpNetTable) ile okuyarak
    Hotspot alt ağındaki bağlı aktif istemcileri döndürür (<0.1ms, 0 process).
    """
    if not _iphlpapi:
        return 0, []
    try:
        size = wintypes.ULONG(0)
        _iphlpapi.GetIpNetTable(None, ctypes.byref(size), False)
        if size.value == 0:
            return 0, []
        buf = ctypes.create_string_buffer(size.value)
        ret = _iphlpapi.GetIpNetTable(ctypes.cast(buf, ctypes.c_void_p), ctypes.byref(size), False)
        if ret != 0:
            return 0, []
        table = ctypes.cast(buf, ctypes.POINTER(_MIB_IPNETTABLE)).contents
        count = 0
        clients = []
        for i in range(table.dwNumEntries):
            row = _MIB_IPNETROW.from_address(ctypes.addressof(table.table) + i * ctypes.sizeof(_MIB_IPNETROW))
            ip_bytes = row.dwAddr.to_bytes(4, "little")
            ip_str = socket.inet_ntoa(ip_bytes)
            # dwType: 3 = dynamic, 4 = static, 2 = invalid
            if ip_str.startswith(prefix) and not ip_str.endswith(".1") and not ip_str.endswith(".255"):
                if row.dwType in (3, 4):
                    count += 1
                    clients.append(ip_str)
        return count, clients
    except Exception:
        return 0, []

def _sockaddr_to_ipv4(sock_address):
    ptr = sock_address.lpSockaddr
    if not ptr:
        return None
    sa = _SOCKADDR_IN.from_address(ptr)
    if sa.sin_family != AF_INET:
        return None
    return socket.inet_ntoa(bytes(sa.sin_addr))

def _walk_ipv4_list(first):
    out, node, guard = [], first, 0
    while node and guard < 64:
        ip = _sockaddr_to_ipv4(node.contents.Address)
        if ip:
            out.append(ip)
        node = node.contents.Next
        guard += 1
    return out

def enumerate_adapters():
    if not _iphlpapi:
        return None
    flags = GAA_FLAG_SKIP_ANYCAST | GAA_FLAG_SKIP_MULTICAST | GAA_FLAG_SKIP_DNS_SERVER | GAA_FLAG_INCLUDE_GATEWAYS
    size  = 32768
    buf   = None
    for _ in range(4):
        buflen = wintypes.ULONG(size)
        buf    = ctypes.create_string_buffer(size)
        ret    = _iphlpapi.GetAdaptersAddresses(AF_UNSPEC, flags, None, ctypes.byref(buf), ctypes.byref(buflen))
        if ret == ERROR_BUFFER_OVERFLOW:
            size = buflen.value + 4096
            continue
        if ret == ERROR_NO_DATA:
            return []
        if ret != 0:
            return None
        break
    else:
        return None

    adapters  = []
    full_size = ctypes.sizeof(_IP_ADAPTER_ADDRESSES)
    curr = ctypes.cast(buf, ctypes.POINTER(_IP_ADAPTER_ADDRESSES))
    while curr:
        a        = curr.contents
        extended = a.Length >= full_size
        ipv4_all = _walk_ipv4_list(a.FirstUnicastAddress)
        adapters.append({
            "name"       : a.FriendlyName or "",
            "guid"       : (a.AdapterName or b"").decode("ascii", errors="replace"),
            "description": a.Description or "",
            "if_index"   : a.IfIndex,
            "if_type"    : a.IfType,
            "oper_status": a.OperStatus,
            "ipv4"       : [ip for ip in ipv4_all if not ip.startswith("169.254.")],
            "gateways"   : _walk_ipv4_list(a.FirstGatewayAddress) if extended else [],
        })
        curr = a.Next
    return adapters

# ==============================================================================
# 4.3 WLANAPI DEFINITIONS (WI-FI RADIO HEALTH)
# ==============================================================================
try:
    _wlanapi = ctypes.windll.wlanapi
except Exception:
    _wlanapi = None

class _WLAN_INTERFACE_INFO(ctypes.Structure):
    _fields_ = [
        ("InterfaceGuid", wintypes.BYTE * 16),
        ("strInterfaceDescription", wintypes.WCHAR * 256),
        ("isState", wintypes.DWORD),
    ]

class _WLAN_INTERFACE_INFO_LIST(ctypes.Structure):
    _fields_ = [
        ("dwNumberOfItems", wintypes.DWORD),
        ("dwIndex", wintypes.DWORD),
        ("InterfaceInfo", _WLAN_INTERFACE_INFO * 1),
    ]

WLAN_INTF_OPCODE_RADIO_STATE = 4

class _WLAN_PHY_RADIO_STATE(ctypes.Structure):
    _fields_ = [
        ("dwPhyIndex", wintypes.DWORD),
        ("dot11SoftwareRadioState", wintypes.DWORD),
        ("dot11HardwareRadioState", wintypes.DWORD),
    ]

class _WLAN_RADIO_STATE(ctypes.Structure):
    _fields_ = [
        ("dwNumberOfPhys", wintypes.DWORD),
        ("PhyRadioState", _WLAN_PHY_RADIO_STATE * 64),
    ]

def get_wifi_interface_info():
    """Birincil Wi-Fi bagdastiricisinin handle ve GUID bilgisini dondurur."""
    if not _wlanapi:
        return None
    h = wintypes.HANDLE()
    v = wintypes.DWORD()
    if _wlanapi.WlanOpenHandle(2, None, ctypes.byref(v), ctypes.byref(h)) != 0:
        return None
    try:
        p_list = ctypes.c_void_p()
        if _wlanapi.WlanEnumInterfaces(h, None, ctypes.byref(p_list)) != 0 or not p_list:
            _wlanapi.WlanCloseHandle(h, None)
            return None
        try:
            info_list = ctypes.cast(p_list, ctypes.POINTER(_WLAN_INTERFACE_INFO_LIST)).contents
            if info_list.dwNumberOfItems > 0:
                item = _WLAN_INTERFACE_INFO.from_address(ctypes.addressof(info_list.InterfaceInfo))
                return h, bytes(item.InterfaceGuid), item.strInterfaceDescription
        finally:
            _wlanapi.WlanFreeMemory(p_list)
        _wlanapi.WlanCloseHandle(h, None)
        return None
    except Exception:
        _wlanapi.WlanCloseHandle(h, None)
        return None

# ==============================================================================
# 5. CONFIG
# ==============================================================================
class Config:
    def __init__(self):
        self.defaults = {
            "adapter_name"        : "Ethernet",
            "check_interval"      : 5,
            "startup_delay"       : 15,
            "log_max_mb"          : DEFAULT_LOG_MAX_MB,
            "auto_start"          : True,
            "auto_ethernet_repair": True,
            "wifi_sleep_guard"    : True,
            "auto_hotspot_manage" : True,
            "auto_wifi_recovery"  : True,
            "monochrome_tray_icon": False,
        }
        self.data = self.load()

    def load(self):
        if os.path.exists(SETTINGS_FILE):
            try:
                with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    raise ValueError("Settings must be a JSON object")
                merged = {**self.defaults, **data}
                bounds = {
                    "check_interval": (3, 300),
                    "startup_delay" : (1, 120),
                    "log_max_mb"    : (1, 100),
                }
                for key, (min_v, max_v) in bounds.items():
                    value = merged.get(key)
                    if isinstance(value, bool) or not isinstance(value, int):
                        merged[key] = self.defaults[key]
                    else:
                        merged[key] = max(min_v, min(max_v, value))
                if not isinstance(merged.get("adapter_name"), str) or not merged["adapter_name"].strip():
                    merged["adapter_name"] = self.defaults["adapter_name"]
                bool_keys = (
                    "auto_start",
                    "auto_ethernet_repair",
                    "wifi_sleep_guard",
                    "auto_hotspot_manage",
                    "auto_wifi_recovery",
                    "monochrome_tray_icon",
                )
                for key in bool_keys:
                    if not isinstance(merged.get(key), bool):
                        merged[key] = self.defaults[key]
                return merged
            except Exception:
                return dict(self.defaults)
        return dict(self.defaults)

    def save(self):
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=4)
        except OSError as e:
            logging.error(f"Ayarlar kaydedilemedi: {e}")
            raise

# ==============================================================================
# 6. NETWORK WORKER
# ==============================================================================
class NetworkWorker:
    HOTSPOT_ON_INTERVAL              = 15    # Hotspot 'On' iken sıfır-süreç (C-API + DNS soket) sağlık kontrol periyodu
    HOTSPOT_OFF_INTERVAL             = 5     # Kapalıyken ve paylaşımın ilk doğrulaması beklenirken
    HOTSPOT_MAX_BACKOFF              = 1800  # Hata sürdükçe bekleme 30s,60s,120s... şeklinde artar, en fazla 30 dk
    HOTSPOT_SHARING_FAIL_LIMIT       = 2     # Kaç ardışık paylaşım/DNS hatasında hotspot yeniden başlatılsın
    HOTSPOT_MAX_CONSECUTIVE_ATTEMPTS = 5     # Sağlıklı duruma hiç geçemeden üst üste en fazla kaç deneme yapılsın (sonrasında devre kesici)
    WIFI_RECOVER_MAX_ATTEMPTS        = 3     # Wi-Fi kartı kaybolunca en fazla kaç otomatik kurtarma denensin (sonra reboot uyarısı)
    HOTSPOT_CIRCUIT_RETRY            = 1800  # Devre kesici açıldıktan kaç sn sonra kendiliğinden bir tur daha denensin
    HOTSPOT_WAIT_BACKOFF             = 60    # Wi-Fi kapalı / Windows internet profili yok gibi "bizim düzeltemeyeceğimiz" durumlarda bekleme

    FAILS_BEFORE_RESET          = 3
    FAILS_BEFORE_RESET_GW_ALIVE = 5  # Gateway yanıt veriyorsa (kart/kablo canlıysa) yanlış reseti önlemek için daha yüksek eşik
    POST_ACTION_GRACE           = 30
    RESET_BACKOFF               = [0, 30, 60, 120, 300, 600]
    STABLE_RESET_CLEAR          = 180
    NETSH_TIMEOUT               = 30
    DHCP_WAIT                   = 25

    CHECK_TARGETS = [
        ("1.1.1.1", 443),        # Cloudflare HTTPS
        ("8.8.8.8", 443),        # Google HTTPS
        ("9.9.9.9", 443),        # Quad9 HTTPS
        ("1.0.0.1", 443),        # Cloudflare Secondary HTTPS
        ("208.67.222.222", 443), # OpenDNS HTTPS
    ]
    ICMP_FALLBACK_IPS = ("1.1.1.1", "8.8.8.8")
    MODULE_KEYS = (
        "auto_ethernet_repair",
        "wifi_sleep_guard",
        "auto_hotspot_manage",
        "auto_wifi_recovery",
    )

    def __init__(self, config):
        self.config = config

        self._running            = threading.Event()
        self._running.set()
        self._stop_event         = threading.Event()
        self._wake_event         = threading.Event()
        self._mid_adapter_toggle = threading.Event()
        self._active             = threading.Event()
        any_enabled = any(self.config.data.get(k, False) for k in self.MODULE_KEYS)
        if any_enabled:
            self._active.set()

        self._reset_lock        = threading.Lock()
        self._hotspot_lock      = threading.Lock()
        self._wifi_recover_lock = threading.Lock()

        self._status      = Status.INITIALIZING if any_enabled else Status.PAUSED
        self._status_lock = threading.Lock()

        # Hotspot
        self._hotspot_last_check           = 0.0
        self._hotspot_backoff_until        = 0.0
        self._hotspot_last_state           = None
        self._wifi_hw_present              = None
        self._hotspot_needs_restart        = None
        self._hotspot_sharing_failures     = 0
        self._hotspot_dead_checks          = 0
        self._hotspot_dns_verified         = False
        self._hotspot_restart_streak        = 0
        self._hotspot_last_restart_ok       = 0.0
        self._hotspot_healthy_since_restart = False
        self._hotspot_unhealthy_attempts    = 0
        self._hotspot_circuit_open          = False
        self._hotspot_circuit_opened_at     = 0.0
        self._hotspot_failure_alerted       = False
        self._hotspot_wait_reason           = None   # Bizim düzeltemeyeceğimiz bekleme sebebi (UI'da gösterilir)
        self.on_alert                       = None   # UI: (title, message) -> tepsi bildirimi
        self.on_tick                        = None   # UI: her izleme turundan sonra (tepsi ipucu güncellemesi)
        self._log_throttle                 = {}
        self._hotspot_virtual_ip           = None
        self._wifi_dead_streak             = 0
        self._wifi_recover_cooldown_until  = 0.0
        self._wifi_recover_attempts        = 0
        self._last_wifi_adapter_name       = None
        self._sleep_guard_last_check       = 0.0
        self._wlan_h                       = None   # Önbelleğe alınmış WLAN istemci handle'ı
        self._wlan_guid                    = None

        # Reset & Baglanti
        self._consecutive_failures = 0
        self._first_failure_at     = None
        self._grace_until          = 0.0
        self._reset_streak         = 0
        self._next_reset_allowed   = 0.0
        self._backoff_logged       = False
        self._healthy_since        = None
        self._cable_unplugged_logged = False
        self._last_adapter_ip      = None
        self._check_rr_idx         = 0

    @property
    def status(self):
        with self._status_lock:
            return self._status

    @status.setter
    def status(self, value: Status):
        with self._status_lock:
            self._status = value

    @property
    def is_active(self):
        return self._active.is_set()

    @is_active.setter
    def is_active(self, value: bool):
        logging.info(f"İzleme kullanıcı tarafından {'AKTİF EDİLDİ' if value else 'DURDURULDU'}.")
        self._active.set() if value else self._active.clear()

    @property
    def running(self):
        return self._running.is_set()

    @running.setter
    def running(self, value: bool):
        if value:
            self._stop_event.clear()
            self._running.set()
        else:
            self._running.clear()
            self._stop_event.set()
            self._wake_event.set()

    def wake(self):
        """Ana izleme döngüsünü bekleme süresini doldurmadan hemen uyandırır."""
        self._wake_event.set()

    def on_adapter_changed(self):
        """Settings'te izlenen Ethernet adaptörü değiştiğinde eski bağlantı sayaçlarını sıfırlar."""
        self._last_adapter_ip        = None
        self._consecutive_failures   = 0
        self._first_failure_at       = None
        self._cable_unplugged_logged = False
        self._reset_streak           = 0
        self._next_reset_allowed     = 0.0
        self._backoff_logged         = False
        self._healthy_since          = None

    def setup_logging(self):
        setup_logging(self.config.data["log_max_mb"])

    def _set_grace(self, _reason=None):
        self._grace_until = time.time() + self.POST_ACTION_GRACE

    def get_adapter_info(self, adapter_name=None, adapters=None):
        """Donus: (is_up: bool, ip_address: str | None)"""
        if not adapter_name:
            adapter_name = self.config.data["adapter_name"]

        if not _iphlpapi:
            return True, None

        if adapters is None:
            adapters = enumerate_adapters()
        if adapters is None:
            return False, None

        for d in adapters:
            if d["name"].lower() == adapter_name.lower():
                is_up = (d["oper_status"] == 1)
                ip = d["ipv4"][0] if d["ipv4"] else None
                if is_up and ip and ip != self._last_adapter_ip:
                    if self._last_adapter_ip is not None:
                        logging.info(f"Ethernet IP adresi değişti: {self._last_adapter_ip} -> {ip}")
                        if self._hotspot_last_state == "On":
                            self._hotspot_needs_restart = f"Ethernet IP adresi değişti ({self._last_adapter_ip} -> {ip})"
                            self._hotspot_last_check    = 0.0
                    self._last_adapter_ip = ip
                return is_up, ip
        return False, None

    @staticmethod
    def _tcp_probe(ip, port, bind_ip=None, timeout=2.0):
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(timeout)
            if bind_ip:
                s.bind((bind_ip, 0))
            s.connect((ip, port))
            return True
        except OSError:
            return False
        finally:
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass

    def _run_checks(self, bind_ip=None):
        """
        Farklı sağlayıcılara (Port 443) round-robin sırayla TCP kontrolü yapar.
        İlk hedef başarılı olursa hemen döner (tek hedefi 5s'de bir dövüp rate-limit yemeyi önler).
        Ethernet IP'sine bağlı denemeler başarısız olursa VPN/tünel koruması için bind etmeden
        ve son çare olarak C-API ICMP ping ile dış erişimi doğrular.
        """
        if not bind_ip:
            return False

        n = len(self.CHECK_TARGETS)
        start = self._check_rr_idx % n
        self._check_rr_idx = (start + 1) % n
        rotated = [self.CHECK_TARGETS[(start + i) % n] for i in range(n)]

        # 1) Ethernet IP'sine bağlı TCP 443 (en fazla 3 farklı sağlayıcı dene)
        for ip, port in rotated[:3]:
            if self._tcp_probe(ip, port, bind_ip=bind_ip, timeout=2.0):
                return True

        # 2) VPN / split-tunnel koruması: bind(eth_ip) VPN güvenlik duvarına takıldıysa
        #    sistem varsayılan rotası üzerinden (bind etmeden) interneti doğrula
        for ip, port in self.CHECK_TARGETS[:2]:
            if self._tcp_probe(ip, port, bind_ip=None, timeout=2.0):
                return True

        # 3) Son çare: TCP geçici tıkanıklığı varsa C-API ICMP ping ile ham IP erişimini doğrula
        for ip in self.ICMP_FALLBACK_IPS:
            if icmp_ping(ip, 1500) is True:
                return True

        return False

    def is_connected(self, bind_ip=None):
        connected = self._run_checks(bind_ip=bind_ip)
        self.status = Status.ACTIVE if connected else Status.PASSIVE
        return connected

    def _raw_check(self, bind_ip=None):
        return self._run_checks(bind_ip=bind_ip)

    def _diagnose_failure(self, adapter, adapters=None):
        """Dönüş: (durum_metni: str, gateway_canli_mi: bool)"""
        if adapters is None:
            adapters = enumerate_adapters() or []
        for d in adapters:
            if d["name"].lower() == adapter.lower():
                gws = d["gateways"]
                if not gws:
                    return "Varsayılan ağ geçidi (Gateway) yok", False
                gw = gws[0]
                alive = icmp_ping(gw, 1000)
                if alive is True:
                    return f"Gateway ({gw}) yanıt veriyor, dış internet erişimi yok", True
                if alive is False:
                    return f"Gateway ({gw}) yanıt vermiyor (yerel hat kopuk)", False
                try:
                    r = run_cmd(["ping", "-n", "1", "-w", "1000", gw], timeout=3, label="ping-gw")
                    if r.returncode == 0 and "TTL=" in r.stdout.upper():
                        return f"Gateway ({gw}) yanıt veriyor, dış internet erişimi yok", True
                    return f"Gateway ({gw}) yanıt vermiyor (yerel hat kopuk)", False
                except Exception:
                    return f"Gateway ({gw}) pinglenemedi", False
        return "Adaptör bilgisi alınamadı", False

    def has_wifi_hardware(self, adapters=None):
        if not _iphlpapi:
            return True
        if adapters is None:
            adapters = enumerate_adapters()
        if adapters is None:
            return True
        wifi = [
            a for a in adapters
            if a["if_type"] == IF_TYPE_IEEE80211 and "wi-fi direct" not in a["description"].lower()
        ]
        return bool(wifi)

    def get_hotspot_virtual_adapter(self, adapters=None):
        """
        Hotspot sanal Wi-Fi Direct adaptörünü C-API ile (<0.2ms, 0 process) bulur.
        Dönüş: (is_up: bool, hotspot_ip: str | None, adapter_name: str | None)
        """
        if not _iphlpapi:
            return False, None, None
        if adapters is None:
            adapters = enumerate_adapters()
        if not adapters:
            return False, None, None

        virtuals = [
            a for a in adapters
            if a["if_type"] == IF_TYPE_IEEE80211 and "wi-fi direct" in a["description"].lower()
        ]
        # 1. Öncelik: Up durumunda ve standart ICS (192.168.137.x) IP'sine sahip olan
        for a in virtuals:
            if a["oper_status"] == 1 and a["ipv4"]:
                for ip in a["ipv4"]:
                    if ip.startswith("192.168.137."):
                        return True, ip, a["name"]
        # 2. Öncelik: Up durumunda ve herhangi bir geçerli IPv4 adresine sahip olan
        for a in virtuals:
            if a["oper_status"] == 1 and a["ipv4"]:
                return True, a["ipv4"][0], a["name"]
        # 3. Öncelik: Up durumunda ancak IP adresini kaybetmiş (veya APIPA'ya düşmüş) olan
        for a in virtuals:
            if a["oper_status"] == 1:
                return True, None, a["name"]

        return False, None, None

    @staticmethod
    def _build_dns_query(domain):
        txid = os.urandom(2)
        header = txid + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00"
        qname = b"".join(
            bytes([len(label)]) + label.encode("ascii")
            for label in domain.split(".") if label
        ) + b"\x00"
        return txid, header + qname + b"\x00\x01\x00\x01"

    @staticmethod
    def _is_valid_dns_reply(resp, txid, allow_nxdomain=False):
        if not resp or len(resp) < 12 or resp[:2] != txid:
            return False
        if (resp[2] & 0x80) == 0:  # QR bit (1 = Response)
            return False
        rcode   = resp[3] & 0x0F
        ancount = int.from_bytes(resp[6:8], "big")
        nscount = int.from_bytes(resp[8:10], "big")
        if rcode == 0 and ancount >= 1:
            return True
        if allow_nxdomain and rcode == 3 and nscount >= 1:
            return True
        return False

    def _probe_hotspot_sharing(self, hotspot_ip):
        """
        Hotspot IP'sindeki Windows ICS DNS vekilini sorgular. İstemcinin DHCP ile adres
        aldığını veya NAT üzerinden internete çıkabildiğini tek başına kanıtlamaz.
        Dönüş: "ok" (geçerli yanıt) / "bad_reply" (vekil canlı ama hata döndürdü, örn. upstream DNS yok)
               / "no_reply" (vekil hiç yanıt vermiyor: port kapalı / kilitli -> hotspot tarafı bozuk)
        """
        # Not: ICS DNS vekili NXDOMAIN yanıtlarında authority kaydı döndürmediği için eski
        # "rastgele alt alan adı" sorgusu hep başarısız olup 3 ayrı ağ isteğine yol açıyordu.
        # Upstream internet zaten Ethernet kontrolüyle doğrulanıyor; burada ICS DNS vekilinin
        # canlı olduğunu tek bir sorguyla kanıtlamak yeterli.
        queries = [("one.one.one.one", False)]
        outcome = "no_reply"
        for domain, allow_nx in queries:
            txid, packet = self._build_dns_query(domain)
            # 1) UDP 53 (en hızlı yol)
            s = None
            got_reply = False
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.settimeout(1.5)
                s.bind((hotspot_ip, 0))
                s.sendto(packet, (hotspot_ip, 53))
                resp, _ = s.recvfrom(512)
                got_reply = True
                if self._is_valid_dns_reply(resp, txid, allow_nxdomain=allow_nx):
                    return "ok"
                outcome = "bad_reply"
            except OSError:
                pass
            finally:
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass

            if got_reply:
                # Vekil yanıt verdi ama geçersiz (örn. upstream yokken hızlı NXDOMAIN) -> TCP'yi boşuna deneme
                continue
            # 2) TCP 53 yedek kontrolü (UDP hiç yanıt alamadıysa)
            s = None
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(1.5)
                s.bind((hotspot_ip, 0))
                s.connect((hotspot_ip, 53))
                tcp_pkt = len(packet).to_bytes(2, "big") + packet
                s.sendall(tcp_pkt)
                hdr = s.recv(2)
                if len(hdr) == 2:
                    length = int.from_bytes(hdr, "big")
                    resp = s.recv(min(length, 512))
                    if self._is_valid_dns_reply(resp, txid, allow_nxdomain=allow_nx):
                        return "ok"
                    if resp:
                        outcome = "bad_reply"
            except OSError:
                pass
            finally:
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
        return outcome

    @staticmethod
    def _host_dns_works():
        """Bilgisayarın kendi DNS çözümlemesi çalışıyor mu? (ICS vekili hata döndürdüğünde suçluyu ayırt etmek için)"""
        try:
            socket.getaddrinfo("one.one.one.one", 443, socket.AF_INET, socket.SOCK_STREAM)
            return True
        except OSError:
            return False

    def _keepalive_and_check_wifi_radio(self):
        """
        Wi-Fi PCIe kartını uyanık tutar (D0 keepalive / RTD3 uyku önleme) ve
        radyo sürücüsünün donanım durumunu C API ile sorgular (~0.2 ms, 0 process).
        ÖNEMLİ: WlanScan veya ağ taraması yapmaz; böylece Windows Konum (Location)
        gizlilik iznini veya geçmişini asla tetiklemez.
        Dönüş: (is_healthy: bool, reason: str)
        """
        if self._wlan_h is None or self._wlan_guid is None:
            info = get_wifi_interface_info()
            if not info:
                return True, "No WLAN NIC"
            self._wlan_h, self._wlan_guid, _desc = info
        h, guid_bytes = self._wlan_h, self._wlan_guid
        try:
            guid_buf = (wintypes.BYTE * 16)(*guid_bytes)
            data_size = wintypes.DWORD()
            p_data = ctypes.c_void_p()
            opcode_type = wintypes.DWORD()

            # WlanQueryInterface doğrudan sürücüye OID_DOT11_NIC_POWER_STATE sorgular,
            # PCIe veriyolunu D0 uyanık tutar ve donanım çökmesini anında tespit eder.
            # WlanScan gibi BSSID taramadığı için Windows Konum geçmişi oluşturmaz.
            ret = _wlanapi.WlanQueryInterface(
                h,
                ctypes.byref(guid_buf),
                WLAN_INTF_OPCODE_RADIO_STATE,
                None,
                ctypes.byref(data_size),
                ctypes.byref(p_data),
                ctypes.byref(opcode_type),
            )
            if ret != 0:
                # Handle geçersizleşmiş olabilir (WlanSvc yeniden başladı / kart resetlendi) -> sonraki turda yeniden aç
                self._close_wlan_handle()
                self._wifi_dead_streak += 1
                if self._wifi_dead_streak >= 3:
                    return False, f"Wi-Fi radyo sürücüsü yanıt vermiyor (C API Hata: {ret})"
                return True, "Driver transient error"

            if p_data:
                try:
                    radio = ctypes.cast(p_data, ctypes.POINTER(_WLAN_RADIO_STATE)).contents
                    phys = [radio.PhyRadioState[i] for i in range(min(radio.dwNumberOfPhys, 64))]
                    if phys and all(p.dot11HardwareRadioState == 2 for p in phys):
                        self._wifi_dead_streak += 1
                        if self._wifi_dead_streak >= 3:
                            return False, "Wi-Fi donanımsal radyo anahtarı kapalı (Hardware Radio Off)"
                        return True, "Hardware radio off transient"
                finally:
                    _wlanapi.WlanFreeMemory(p_data)

            self._wifi_dead_streak = 0
            return True, "OK"
        except Exception:
            self._close_wlan_handle()
            return True, "OK"

    def _close_wlan_handle(self):
        h, self._wlan_h, self._wlan_guid = self._wlan_h, None, None
        if h is not None and _wlanapi:
            try:
                _wlanapi.WlanCloseHandle(h, None)
            except Exception:
                pass

    def _check_hotspot_health(self, adapters=None):
        """
        Alt süreç açmadan sanal adaptörü, servisleri, DHCP/DNS ve radyoyu denetler.
        Dönüş: (is_healthy: bool, needs_restart: bool, reason: str)
        """
        v_up, v_ip, v_name = self.get_hotspot_virtual_adapter(adapters=adapters)
        previous_dead = self._hotspot_dead_checks
        self._hotspot_dead_checks = 0
        if not v_up:
            self._hotspot_virtual_ip = None
            self._hotspot_sharing_failures = 0
            return False, False, "Hotspot sanal adaptörü kapalı"

        if not v_ip:
            self._hotspot_virtual_ip = None
            self._hotspot_dns_verified = False
            if self.status != Status.ACTIVE:
                return True, False, "Ethernet interneti bekleniyor"
            self._hotspot_dead_checks = previous_dead + 1
            if self._hotspot_dead_checks < self.HOTSPOT_SHARING_FAIL_LIMIT:
                return True, False, "Hotspot IP adresi bekleniyor"
            return False, True, f"Hotspot sanal adaptörü ('{v_name}') IP adresini kaybetti"

        self._hotspot_virtual_ip = v_ip

        if is_service_running("icssvc") is False:
            return False, True, "icssvc (Mobil Etkin Nokta) servisi çalışmıyor"

        if is_service_running("SharedAccess") is False:
            return False, True, "SharedAccess (ICS İnternet Paylaşımı) servisi çalışmıyor"

        # DNS vekili canlı olsa bile NAT sürücüsü çöktüyse cihazlar hiçbir yere bağlanamaz
        ipnat_st = get_service_status("ipnat")
        if ipnat_st and ipnat_st[0] == SERVICE_STOPPED and ipnat_st[1] != 0:
            return False, True, f"ipnat (ICS NAT) sürücüsü hata kodu {ipnat_st[1]} ile durmuş"

        ports = get_hotspot_udp_ports(v_ip)
        dhcp_missing = ports is not None and 67 not in ports
        probe = self._probe_hotspot_sharing(v_ip)
        if probe == "ok" and not dhcp_missing:
            if not self._hotspot_dns_verified:
                self._hotspot_dns_verified = True
                dhcp = "dinleniyor" if ports is not None else "durumu okunamadı"
                logging.info(f"Hotspot DNS yanıtı doğrulandı, DHCP (UDP 67) {dhcp} (Gateway: {v_ip}).")
            elif self._hotspot_sharing_failures > 0:
                logging.info(f"Hotspot internet paylaşımı kendiliğinden normale döndü (Gateway: {v_ip}).")
            self._hotspot_sharing_failures = 0

            # 0) Aktif bağlı istemci var mı? (Telefon, tablet vb.)
            prefix = v_ip.rsplit(".", 1)[0] + "."
            client_count, _ = get_hotspot_clients_count(prefix=prefix)
            if client_count > 0:
                # İstemciler aktif olarak bağlı ve internet paylaşımı doğrulanmış.
                # Bağlantıyı asla kesme ve reset atma!
                self._wifi_dead_streak = 0
                if self.config.data.get("wifi_sleep_guard", True):
                    self._keepalive_and_check_wifi_radio()
                return True, False, "OK"

            # 1) Wi-Fi radyo keepalive (RTD3 uyku engelleme) ve canlılık kontrolü
            if self.config.data.get("wifi_sleep_guard", True):
                radio_ok, radio_err = self._keepalive_and_check_wifi_radio()
                if not radio_ok:
                    return False, True, radio_err

            return True, False, "OK"

        # Ethernet'in kendisinde o an internet yoksa Hotspot'u suçlama
        if self.status != Status.ACTIVE:
            return True, False, "Ethernet interneti bekleniyor"

        # Vekil yanıt verdi ama hata döndürdü: bilgisayarın kendisi de isim çözemiyorsa sorun
        # okul/ISS DNS'inde demektir; hotspot'u yeniden başlatmak işe yaramaz -> bekle.
        if not dhcp_missing and probe == "bad_reply" and not self._host_dns_works():
            self._log_throttled(
                "hs_upstream_dns", logging.WARNING,
                "Hotspot DNS vekili hata döndürüyor ancak bilgisayarın kendi DNS çözümlemesi de çalışmıyor "
                "(üst ağ DNS sorunu). Hotspot yeniden başlatılmayacak, DNS'in düzelmesi bekleniyor.",
                every=300,
            )
            return True, False, "Upstream DNS bekleniyor"

        self._hotspot_sharing_failures += 1
        n = self._hotspot_sharing_failures
        if ports == set() and probe == "no_reply":
            self._hotspot_dead_checks = previous_dead + 1
            n = self._hotspot_dead_checks

        problems = []
        if dhcp_missing:
            problems.append("DHCP (UDP 67) dinlenmiyor")
        if probe != "ok":
            if ports is not None and 53 not in ports:
                problems.append("DNS (UDP 53) dinlenmiyor")
            else:
                problems.append("DNS hata döndürdü" if probe == "bad_reply" else "DNS yanıt vermiyor")
        reason = f"Hotspot {v_ip} — {', '.join(problems)} ({n}/{self.HOTSPOT_SHARING_FAIL_LIMIT})"
        if n >= self.HOTSPOT_SHARING_FAIL_LIMIT:
            return False, True, reason
        logging.warning(f"{reason}. Tekrar kontrol edilecek...")
        return True, False, "Paylaşım tekrar denenecek"

    @property
    def hotspot_circuit_open(self):
        return self._hotspot_circuit_open

    def hotspot_summary(self):
        """UI için kısa hotspot durumu: None (sorun yok / izlenmiyor) veya kısa metin."""
        if self._wifi_hw_present is False:
            return "Wi-Fi adapter missing - reboot may be needed"
        if not self.config.data.get("auto_hotspot_manage", True):
            return None
        if self._hotspot_circuit_open:
            return "Hotspot paused - OS error"
        if self._hotspot_wait_reason:
            return "Hotspot waiting (Wi-Fi off / no internet profile)"
        if self._hotspot_unhealthy_attempts > 0 or self._hotspot_needs_restart or self._hotspot_sharing_failures > 0:
            return "Hotspot repairing"
        return None

    def reset_hotspot_circuit(self):
        self._hotspot_dead_checks          = 0
        self._hotspot_sharing_failures     = 0
        self._hotspot_circuit_open          = False
        self._hotspot_unhealthy_attempts    = 0
        self._hotspot_restart_streak        = 0
        self._hotspot_healthy_since_restart = False
        self._hotspot_backoff_until         = 0.0
        self._hotspot_last_check            = 0.0
        self._hotspot_circuit_opened_at     = 0.0

    def _alert(self, title, message):
        """Kullanıcıya tepsi bildirimi gönderir (UI tarafı on_alert'i bağlar)."""
        cb = self.on_alert
        if cb:
            try:
                cb(title, message)
            except Exception:
                pass

    def _trip_hotspot_circuit(self, reason=None):
        """Paylaşım onarılamadığında tekrarlanan kesintileri sınırla."""
        self._hotspot_circuit_open          = True
        self._hotspot_last_state            = "Off"
        self._hotspot_needs_restart         = None
        self._hotspot_healthy_since_restart = False
        self._hotspot_circuit_opened_at     = time.time()
        ipnat_note = ""
        ipnat_st = get_service_status("ipnat")
        # ipnat paylaşım durduğunda geçici olarak 31 döndürebilir ve sonra kendiliğinden yüklenebilir.
        if ipnat_st and ipnat_st[0] == SERVICE_STOPPED and ipnat_st[1] != 0:
            ipnat_note = f" (ipnat durmuş, son hata kodu {ipnat_st[1]})"
        retry_note = (f"{self.HOTSPOT_CIRCUIT_RETRY // 60} dk sonra otomatik olarak bir tur daha denenecek "
                      "(veya 'Restart Mobile Hotspot'a tıklayın).")
        failure = reason or f"Hotspot {self._hotspot_unhealthy_attempts} denemede doğrulanamadı{ipnat_note}."
        logging.error(f"{failure} Otomatik onarım duraklatıldı. {retry_note}")
        self._hotspot_failure_alerted = True
        self._hotspot_dead_checks = 0
        self._alert(
            "Hotspot onarılamadı",
            reason or f"Otomatik onarım {self.HOTSPOT_CIRCUIT_RETRY // 60} dk duraklatıldı. Telefonlar internetsiz olabilir.",
        )

    def _mark_hotspot_healthy(self, reason="OK"):
        if reason != "OK":
            # Geçici "bekle/tekrar dene" sonucu: kurtarma merdivenini ve devre kesici sayaçlarını sıfırlama,
            # aksi halde paylaşım hatası hiçbir zaman 2. basamağa (servis yenileme) ilerleyemez.
            return
        if self._hotspot_last_state != "On":
            logging.info(f"Mobil Etkin Nokta (Hotspot) aktif (Gateway: {self._hotspot_virtual_ip}).")
        if self._hotspot_failure_alerted:
            self._hotspot_failure_alerted = False
            self._alert("Hotspot düzeldi", "Yerel paylaşım kontrolleri geçti.")
        self._hotspot_last_state            = "On"
        self._hotspot_wait_reason           = None
        self._hotspot_unhealthy_attempts    = 0
        self._hotspot_circuit_open          = False
        self._hotspot_backoff_until         = 0.0
        self._hotspot_healthy_since_restart = True
        if time.time() - self._hotspot_last_restart_ok > 180:
            self._hotspot_restart_streak = 0

    def _repair_stale_hotspot_share(self):
        """True ise bu turda normal yeniden başlatma/servis onarımı yapılmaz."""
        if (not self.is_active or self.status != Status.ACTIVE or self._reset_lock.locked()
                or not self.config.data.get("auto_hotspot_manage", True)):
            return True
        adapter = self.config.data["adapter_name"]
        upstream = next((a for a in enumerate_adapters() or []
                         if a["name"].lower() == adapter.lower() and a["oper_status"] == 1
                         and a["if_type"] == IF_TYPE_ETHERNET_CSMACD and a["ipv4"]), None)
        if not upstream:
            return True

        self._set_grace("ICS kontrolü")
        try:
            result = run_network_recovery(upstream, hotspot=True)
            tokens = result.stdout.split()
            if result.returncode == 0 and tokens == ["NONE"]:
                return False
            if result.returncode == 0 and tokens == ["WAIT"]:
                self._log_throttled("ics_busy", logging.WARNING,
                                    "Hotspot kullanımda veya durum değişti. ICS temizliği ertelendi.", every=60)
                self._hotspot_last_check = time.time()
                if self._hotspot_dead_checks >= 6:
                    self._hotspot_backoff_until = time.time() + self.HOTSPOT_WAIT_BACKOFF
                return True
            if "STOPPING" in tokens:
                logging.warning(f"Eski Wi-Fi Direct paylaşım kaydı için onarım sonucu: {_one_line(result.stdout)}")
            if result.returncode == 0 and "CLEARED" in tokens and "ON" in tokens:
                self._hotspot_unhealthy_attempts += 1
                self._hotspot_last_state = "On"
                self._hotspot_dns_verified = False
                self._hotspot_sharing_failures = 0
                self._hotspot_dead_checks = 0
                self._hotspot_last_check = time.time()
                self._set_grace("ICS onarıldı")
                logging.info("Eski ICS ataması kaldırıldı. DHCP ve DNS yeniden doğrulanacak.")
                return True
            recover_start = "STOPPING" in tokens and "ON" not in tokens
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            logging.error(f"ICS denetimi tamamlanamadı: {type(exc).__name__}")
            recover_start = isinstance(exc, subprocess.TimeoutExpired)

        if recover_start:
            # PowerShell zaman aşımı, finally içindeki açma girişimini yarıda kesebilir.
            try:
                self._start_or_restart_hotspot_ps(force_restart=False)
            except (OSError, subprocess.TimeoutExpired):
                logging.error("Hotspot tekrar açılamadı.")
        self._trip_hotspot_circuit("ICS ataması güvenle onarılamadı. Paylaşım ayarlarını kontrol edin.")
        return True

    def _recover_hotspot_services(self):
        """Önce paylaşım oturumunu kapat. Servis süreçlerini zorla sonlandırma."""
        if not self._stop_hotspot_ps():
            logging.warning("Hotspot'un kapandığı doğrulanamadı. Servislere dokunulmadı.")
            return
        logging.warning("Hotspot servisleri (icssvc / SharedAccess) yeniden başlatılıyor...")
        try:
            for svc in ("icssvc", "SharedAccess"):
                if is_service_running(svc):
                    result = run_cmd(["net", "stop", svc], timeout=15, label=f"net-stop-{svc}")
                    if result.returncode != 0:
                        break
        except (OSError, subprocess.TimeoutExpired):
            logging.warning("Servis durdurma işlemi tamamlanamadı.")
        finally:
            for svc in ("SharedAccess", "icssvc"):
                st = get_service_status(svc)
                if st and st[0] == SERVICE_STOPPED:
                    try:
                        run_cmd(["net", "start", svc], timeout=15, label=f"net-start-{svc}")
                    except (OSError, subprocess.TimeoutExpired):
                        logging.warning(f"{svc} başlatılamadı.")

    def _start_or_restart_hotspot_ps(self, force_restart=False):
        """
        Tek bir PowerShell çağrısıyla Hotspot'u başlatır veya (açık görünse bile)
        kapatıp temizce bekledikten sonra yeniden açarak ICS/NAT köprüsünü tazeler.
        Başlatma sonrası 6 saniye boyunca Hotspot'un Windows (icssvc/IPNAT) tarafından
        geri kapatılmadığını doğrular; kapatıldıysa 'START_ABORTED' döndürür.
        """
        force_flag = "$true" if force_restart else "$false"
        ps_script = (
            "$ErrorActionPreference = 'Stop'; "
            f"$forceRestart = {force_flag}; "
            "$cp = [Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType = WindowsRuntime]::GetInternetConnectionProfile(); "
            "if (-not $cp) { Write-Output 'NO_PROFILE'; exit 0 }; "
            "$tm = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager, Windows.Networking.NetworkOperators, ContentType = WindowsRuntime]::CreateFromConnectionProfile($cp); "
            "if (-not $tm) { Write-Output 'NO_MANAGER'; exit 0 }; "
            "Add-Type -AssemblyName System.Runtime.WindowsRuntime; "
            "$ext = [System.WindowsRuntimeSystemExtensions]; "
            "$asTaskMethod = ($ext.GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]; "
            "$asTask = $asTaskMethod.MakeGenericMethod([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult]); "
            "$state = $tm.TetheringOperationalState.ToString(); "
            "if ($state -eq 'InTransition') { Write-Output 'IN_TRANSITION'; exit 0 }; "
            "if ($state -eq 'On' -and -not $forceRestart) { Write-Output 'ALREADY_ON'; exit 0 }; "
            "if ($state -eq 'On') { "
            "    $stopOp = $tm.StopTetheringAsync(); "
            "    $stopTask = $asTask.Invoke($null, @($stopOp)); "
            "    if (-not $stopTask.Wait(15000) -or $stopTask.Result.Status.ToString() -ne 'Success') { throw 'Stop_failed' }; "
            "    for ($w = 0; $w -lt 20; $w++) { "
            "        if ($tm.TetheringOperationalState.ToString() -eq 'Off') { break }; "
            "        Start-Sleep -Milliseconds 500; "
            "    }; "
            "    if ($tm.TetheringOperationalState.ToString() -ne 'Off') { Write-Output 'IN_TRANSITION'; exit 0 }; "
            "    Start-Sleep -Milliseconds 3000; "
            "}; "
            "$op = $tm.StartTetheringAsync(); "
            "$task = $asTask.Invoke($null, @($op)); "
            "if (-not $task.Wait(30000)) { throw 'Start_timed_out' }; "
            "$result = $task.Result; "
            "if ($result.Status.ToString() -eq 'Success') { "
            "    for ($k = 0; $k -lt 12; $k++) { "
            "        Start-Sleep -Milliseconds 500; "
            "        $post = $tm.TetheringOperationalState.ToString(); "
            "        if ($post -eq 'Off') { Write-Output 'START_ABORTED'; exit 0 }; "
            "    }; "
            "    $finalState = $tm.TetheringOperationalState.ToString(); "
            "    if ($finalState -eq 'InTransition') { Write-Output 'IN_TRANSITION'; exit 0 }; "
            "    if ($finalState -ne 'On') { Write-Output 'START_ABORTED'; exit 0 }; "
            "    if ($state -eq 'On' -or $forceRestart) { Write-Output 'RESTARTED' } else { Write-Output 'STARTED' } "
            "} else { throw ('Start_failed: ' + $result.Status.ToString()) }"
        )
        return run_cmd(
            ["powershell", "-NoLogo", "-NoProfile", "-NonInteractive",
             "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
             "-Command", ps_script],
            timeout=70, label="ps-hotspot-manage",
        )

    def _log_throttled(self, key, level, msg, every=300):
        """Aynı mesajı her seferinde değil, en fazla `every` sn'de bir yazar (tekrar sayısıyla)."""
        now = time.time()
        last, cnt = self._log_throttle.get(key, (0.0, 0))
        if now - last >= every:
            extra = f" (son kayıttan beri {cnt} kez daha tekrarlandı)" if cnt else ""
            logging.log(level, msg + extra)
            self._log_throttle[key] = (now, 0)
        else:
            self._log_throttle[key] = (last, cnt + 1)

    def _hotspot_backoff_delay(self, n, base=30):
        """Ardışık n. hata için kademeli bekleme: 30s, 60s, 120s, 240s ... (üst sınır HOTSPOT_MAX_BACKOFF)."""
        return min(base * (2 ** max(0, n - 1)), self.HOTSPOT_MAX_BACKOFF)

    def _stop_hotspot_ps(self):
        """Hotspot'un kapalı olduğunu Windows doğrularsa True döner."""
        ps_script = (
            "$ErrorActionPreference = 'Stop'; "
            "$cp = [Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType = WindowsRuntime]::GetInternetConnectionProfile(); "
            "if (-not $cp) { exit 1 }; "
            "$tm = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager, Windows.Networking.NetworkOperators, ContentType = WindowsRuntime]::CreateFromConnectionProfile($cp); "
            "if (-not $tm) { exit 1 }; "
            "if ($tm.TetheringOperationalState.ToString() -eq 'Off') { exit 0 }; "
            "if ($tm.TetheringOperationalState.ToString() -ne 'On') { exit 1 }; "
            "Add-Type -AssemblyName System.Runtime.WindowsRuntime; "
            "$ext = [System.WindowsRuntimeSystemExtensions]; "
            "$m = ($ext.GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]; "
            "$m = $m.MakeGenericMethod([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult]); "
            "$t = $m.Invoke($null, @($tm.StopTetheringAsync())); "
            "if (-not $t.Wait(15000) -or $t.Result.Status.ToString() -ne 'Success') { exit 1 }; "
            "Start-Sleep -Milliseconds 1500; "
            "if ($tm.TetheringOperationalState.ToString() -ne 'Off') { exit 1 }"
        )
        try:
            result = run_cmd(["powershell", "-NoLogo", "-NoProfile", "-NonInteractive",
                              "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                              "-Command", ps_script], timeout=25, label="ps-hotspot-stop")
            return result.returncode == 0
        except Exception as e:
            logging.warning(f"Hotspot durdurulamadı: {e}")
            return False

    def _maintain_wifi_independent(self, adapters=None):
        """
        Auto Hotspot Monitor kapalıyken, Hotspot devre kesicisi açıkken veya Ethernet bağlı değilken
        Auto Wi-Fi Recovery ve Wi-Fi D0 Sleep Guard modüllerinin bağımsız çalışmasını sağlar.
        """
        want_recovery = self.config.data.get("auto_wifi_recovery", True)
        want_guard    = self.config.data.get("wifi_sleep_guard", True)
        if not want_recovery and not want_guard:
            return
        if adapters is None:
            adapters = enumerate_adapters()
        wifi = self.has_wifi_hardware(adapters=adapters)
        if wifi:
            self.get_wifi_adapter_name(adapters=adapters)
            self._wifi_recover_attempts = 0
        if wifi != self._wifi_hw_present:
            if wifi:
                logging.info("Kullanılabilir Wi-Fi bağdaştırıcısı algılandı.")
            else:
                logging.warning("Kullanılabilir Wi-Fi bağdaştırıcısı bulunamadı (devre dışı veya Kod 10 hatası).")
            self._wifi_hw_present = wifi
        if not wifi:
            if want_recovery:
                self._trigger_wifi_recovery()
            return
        if not want_guard:
            return
        now = time.time()
        if now - self._sleep_guard_last_check >= self.HOTSPOT_ON_INTERVAL:
            self._sleep_guard_last_check = now
            radio_ok, radio_err = self._keepalive_and_check_wifi_radio()
            if not radio_ok:
                self._log_throttled("wifi_radio_dead", logging.WARNING, f"Wi-Fi radyo sağlık hatası: {radio_err}", every=120)
                if want_recovery:
                    self._trigger_wifi_recovery(reason=radio_err)

    def manage_hotspot(self, force=False, adapters=None, wait=False):
        if not force and not self.config.data.get("auto_hotspot_manage", True):
            self._maintain_wifi_independent(adapters=adapters)
            return

        # Devre kesici açıksa (Windows ICS/IPNAT kilitli), Hotspot denemelerini duraklat ama Wi-Fi modüllerini sürdür
        if not force and self._hotspot_circuit_open:
            if time.time() - self._hotspot_circuit_opened_at >= self.HOTSPOT_CIRCUIT_RETRY:
                logging.info("Hotspot devre kesici bekleme süresi doldu -> otomatik onarım bir tur daha denenecek.")
                self.reset_hotspot_circuit()
            else:
                self._maintain_wifi_independent(adapters=adapters)
                return

        # Arka planda zaten bir Hotspot/Wi-Fi kurtarma işlemi sürüyorsa Wi-Fi durumuna dokunma (kendi resetimizi hata sanma)
        if not wait and self._hotspot_lock.locked():
            return

        now = time.time()
        if adapters is None:
            adapters = enumerate_adapters()
        wifi = self.has_wifi_hardware(adapters=adapters)
        if wifi:
            self.get_wifi_adapter_name(adapters=adapters)
            self._wifi_recover_attempts = 0
        if wifi != self._wifi_hw_present:
            if wifi:
                logging.info("Kullanılabilir Wi-Fi bağdaştırıcısı algılandı. Hotspot yönetimi devrede.")
                self.reset_hotspot_circuit()
            else:
                logging.warning("Kullanılabilir Wi-Fi bağdaştırıcısı bulunamadı (devre dışı veya Kod 10 hatası). Hotspot atlandı.")
            self._wifi_hw_present = wifi
        if not wifi:
            if self.config.data.get("auto_wifi_recovery", True):
                self._trigger_wifi_recovery()
            return

        if not force and now < self._hotspot_backoff_until:
            return

        interval = (
            self.HOTSPOT_ON_INTERVAL
            if (self._hotspot_last_state == "On" and self._hotspot_dns_verified
                and not self._hotspot_sharing_failures and not self._hotspot_needs_restart)
            else self.HOTSPOT_OFF_INTERVAL
        )
        if not force and not self._hotspot_needs_restart and (now - self._hotspot_last_check < interval):
            return
        if not self._hotspot_lock.acquire(blocking=wait):
            return
        self._hotspot_last_check = now

        # Hızlı sağlık kontrolünü ayrı thread açmadan doğrudan yap (<5ms, 0 thread spawn);
        # yalnızca gerçekten başlatma/yeniden başlatma gerekiyorsa arka plan thread'i başlat.
        prechecked = None
        if not wait and not self._hotspot_needs_restart:
            try:
                healthy, health_restart, reason = self._check_hotspot_health(adapters)
            except Exception as e:
                self._hotspot_lock.release()
                logging.error(f"Hotspot sağlık kontrolü hatası: {e}")
                return
            if healthy:
                self._mark_hotspot_healthy(reason)
                self._hotspot_lock.release()
                return
            prechecked = (healthy, health_restart, reason)

        if wait:
            self._hotspot_worker(adapters)
        else:
            try:
                threading.Thread(target=self._hotspot_worker, args=(adapters, prechecked), daemon=True).start()
            except Exception as e:
                self._hotspot_lock.release()
                logging.error(f"Hotspot iş parçacığı başlatılamadı: {e}")

    def _hotspot_worker(self, adapters=None, prechecked=None):
        try:
            restart_reason = self._hotspot_needs_restart
            needs_restart  = bool(restart_reason)

            if not needs_restart:
                if prechecked is not None:
                    healthy, health_restart, reason = prechecked
                else:
                    healthy, health_restart, reason = self._check_hotspot_health(adapters)
                if healthy:
                    self._mark_hotspot_healthy(reason)
                    return

                # Önceki 5 deneme de sağlıklı duruma hiç ulaşamadıysa yeni deneme başlatmadan devre kesiciyi aç
                if self._hotspot_unhealthy_attempts >= self.HOTSPOT_MAX_CONSECUTIVE_ATTEMPTS:
                    self._trip_hotspot_circuit()
                    return

                if health_restart:
                    if (self._hotspot_dead_checks >= self.HOTSPOT_SHARING_FAIL_LIMIT
                            and self._repair_stale_hotspot_share()):
                        return
                    needs_restart  = True
                    restart_reason = reason
                elif self._hotspot_last_state == "On":
                    logging.warning(f"Mobil Etkin Nokta kapandı ({reason}) -> tekrar açılacak.")
                    self._hotspot_last_state = "Off"

            if needs_restart:
                self._log_throttled("hs_restart", logging.WARNING, f"Hotspot internet paylaşımı yenileniyor (Sebep: {restart_reason})...", every=120)

            self._set_grace("hotspot başlatılıyor/yenileniyor")

            # Bu denemeyi say (yalnızca _mark_hotspot_healthy ile sıfırlanır)
            self._hotspot_unhealthy_attempts += 1
            attempt = self._hotspot_unhealthy_attempts

            # Kademeli kurtarma merdiveni: 2. ve 4. denemede icssvc/SharedAccess servisleri yenilenir.
            # NOT: Wi-Fi adaptörünü otomatik kapatıp açmak bilerek YOK: Realtek 8852CE sürücüsü hotspot
            # kararsızken disable/enable edilince Kod 10'a ('version number is incorrect') düşüp yalnızca
            # yeniden başlatmayla dönüyor (2026-12-17 ve 2026-12-21 olayları).
            recovered_this_turn = False
            if attempt in (2, 4):
                self._recover_hotspot_services()
                recovered_this_turn = True

            result = None
            try:
                result = self._start_or_restart_hotspot_ps(force_restart=needs_restart)
            except subprocess.TimeoutExpired:
                if not recovered_this_turn:
                    self._recover_hotspot_services()
                    recovered_this_turn = True
                result = self._start_or_restart_hotspot_ps(force_restart=True)

            out = (result.stdout or "") if result else ""
            tokens = set(out.split())

            # Windows StartTetheringAsync 'Success' dönüp 1-6 sn içinde geri kapattıysa (IPNAT/SharedAccess kilitlenmesi):
            # Bu turda servis yenilenmediyse bir kez yenileyip dene.
            if "START_ABORTED" in tokens and not recovered_this_turn:
                logging.warning("Mobil Etkin Nokta başlatıldı ancak Windows (icssvc/SharedAccess/IPNAT) birkaç saniye içinde geri kapattı -> servisler yenilenip tekrar denenecek.")
                self._recover_hotspot_services()
                recovered_this_turn = True
                try:
                    result = self._start_or_restart_hotspot_ps(force_restart=True)
                    out = (result.stdout or "") if result else ""
                    tokens = set(out.split())
                except subprocess.TimeoutExpired:
                    out = ""
                    tokens = set()

            err_text = ((result.stderr or "") + " " + (result.stdout or "")) if result else ""
            wait_reason = None
            if "NO_PROFILE" in tokens:
                wait_reason = "Windows bu bilgisayarda internet bağlantı profili görmüyor (NCSI 'internet yok' diyor)"
            elif "WiFiDeviceOff" in err_text:
                wait_reason = "Wi-Fi kapalı (uçak modu veya Wi-Fi anahtarı)"
            if wait_reason:
                # Servis restart / Wi-Fi reset bunu düzeltmez: denemeyi sayma, merdiveni ilerletme, devre kesiciyi açma.
                self._hotspot_unhealthy_attempts = max(0, self._hotspot_unhealthy_attempts - 1)
                self._hotspot_last_state            = "Off"
                self._hotspot_healthy_since_restart = False
                self._hotspot_wait_reason           = wait_reason
                self._hotspot_backoff_until         = time.time() + self.HOTSPOT_WAIT_BACKOFF
                self._log_throttled("hs_wait", logging.WARNING,
                                    f"Hotspot başlatılamıyor: {wait_reason}. {self.HOTSPOT_WAIT_BACKOFF}s sonra tekrar bakılacak.",
                                    every=600)
                return
            self._hotspot_wait_reason = None

            if "ALREADY_ON" in tokens:
                # Sanal adaptör henüz görünmemiş olabilir. Çalışan hotspot'u kesmeden doğrula.
                self._hotspot_last_state = "On"
                self._hotspot_dns_verified = False
                self._hotspot_last_check = time.time()
                logging.info("Windows hotspot'u açık bildiriyor. DHCP ve DNS kontrol edilecek.")
            elif "STARTED" in tokens or "RESTARTED" in tokens:
                self._hotspot_needs_restart    = None
                self._hotspot_sharing_failures = 0
                self._hotspot_dead_checks      = 0
                self._hotspot_dns_verified     = False
                logging.info("Mobil Etkin Nokta açıldı. DHCP ve DNS kontrol edilecek.")
                self._hotspot_last_state = "On"
                nowt = time.time()
                self._hotspot_last_check = nowt
                if self._hotspot_healthy_since_restart or self._hotspot_restart_streak == 0:
                    self._hotspot_restart_streak = 1
                else:
                    self._hotspot_restart_streak += 1
                self._hotspot_healthy_since_restart = False
                self._hotspot_last_restart_ok = nowt
                if self._hotspot_restart_streak > 1:
                    d = self._hotspot_backoff_delay(self._hotspot_restart_streak - 1)
                    self._hotspot_backoff_until = nowt + d
                    logging.warning(f"Hotspot kısa sürede tekrar bozuldu ({attempt}/{self.HOTSPOT_MAX_CONSECUTIVE_ATTEMPTS}. deneme). Sonraki otomatik kontrol en erken {d}s sonra.")
                self._set_grace("hotspot başlatıldı")
            elif "START_ABORTED" in tokens:
                self._hotspot_last_state            = "Off"
                self._hotspot_healthy_since_restart = False
                if self._hotspot_unhealthy_attempts >= self.HOTSPOT_MAX_CONSECUTIVE_ATTEMPTS:
                    self._trip_hotspot_circuit()
                else:
                    delay = self._hotspot_backoff_delay(self._hotspot_unhealthy_attempts)
                    self._hotspot_backoff_until = time.time() + delay
                    logging.error(
                        f"Mobil Etkin Nokta başlatıldıktan hemen sonra Windows tarafından kapatıldı "
                        f"(ICS/IPNAT hatası, {attempt}/{self.HOTSPOT_MAX_CONSECUTIVE_ATTEMPTS}. deneme). {delay}s sonra tekrar denenecek."
                    )
            elif "IN_TRANSITION" in tokens:
                self._hotspot_last_state            = "Off"
                self._hotspot_healthy_since_restart = False
                if self._hotspot_unhealthy_attempts >= self.HOTSPOT_MAX_CONSECUTIVE_ATTEMPTS:
                    self._trip_hotspot_circuit()
                else:
                    delay = self._hotspot_backoff_delay(self._hotspot_unhealthy_attempts)
                    self._hotspot_backoff_until = time.time() + delay
                    logging.warning(
                        f"Hotspot 'InTransition' (geçiş) durumunda takılı "
                        f"({attempt}/{self.HOTSPOT_MAX_CONSECUTIVE_ATTEMPTS}. deneme). Sonraki deneme {delay}s sonra."
                    )
            else:
                self._hotspot_last_state            = "Off"
                self._hotspot_healthy_since_restart = False
                if self._hotspot_unhealthy_attempts >= self.HOTSPOT_MAX_CONSECUTIVE_ATTEMPTS:
                    self._trip_hotspot_circuit()
                else:
                    delay = self._hotspot_backoff_delay(self._hotspot_unhealthy_attempts)
                    self._hotspot_backoff_until = time.time() + delay
                    err_msg = _one_line((result.stderr or result.stdout) if result else "Bilinmeyen hata")
                    logging.error(
                        f"Mobil Etkin Nokta başlatılamadı ({err_msg[:200]}, "
                        f"{attempt}/{self.HOTSPOT_MAX_CONSECUTIVE_ATTEMPTS}. deneme). {delay}s sonra tekrar denenecek."
                    )
        except Exception as e:
            self._hotspot_last_state            = "Off"
            self._hotspot_healthy_since_restart = False
            if self._hotspot_unhealthy_attempts >= self.HOTSPOT_MAX_CONSECUTIVE_ATTEMPTS:
                self._trip_hotspot_circuit()
            else:
                delay = self._hotspot_backoff_delay(max(1, self._hotspot_unhealthy_attempts))
                self._hotspot_backoff_until = time.time() + delay
                logging.error(f"Hotspot işlemi sırasında hata: {e} ({self._hotspot_unhealthy_attempts}/{self.HOTSPOT_MAX_CONSECUTIVE_ATTEMPTS}. deneme). {delay}s sonra tekrar denenecek.")
        finally:
            self._hotspot_lock.release()

    def _try_ethernet_renew(self, nic):
        """Kira sorunu varsa yalnızca izlenen kartta yenile. Gerçek erişimi ayrıca denetle."""
        try:
            result = run_network_recovery(nic, hotspot=False)
            if result.returncode == 0 and result.stdout.strip() == "SKIP":
                up, ip = self.get_adapter_info(nic["name"])
                return bool(up and ip and ip not in nic["ipv4"] and self._raw_check(bind_ip=ip))
            tokens = result.stdout.split()
            reason = ("DHCP reddi" if "1002" in tokens else
                      "DHCP yenileme hatası" if "1003" in tokens else "IP veya ağ geçidi eksik")
            if "RENEW" in tokens:
                logging.warning(f"{reason}. '{nic['name']}' için DHCP yenileme denendi.")
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            logging.warning(f"DHCP yenileme tamamlanamadı: {type(exc).__name__}")
        # Windows komut başarısız olsa bile kendi DHCP denemesini tamamlamış olabilir.
        for attempt in range(4):
            if attempt and self._stop_event.wait(2):
                return False
            up, ip = self.get_adapter_info(nic["name"])
            if not up:
                return False
            if ip:
                return self._raw_check(bind_ip=ip)
        return False

    def reset_adapter_logic(self, is_manual=False):
        if not self._reset_lock.acquire(blocking=False):
            logging.info("Reset isteği atlandı: zaten bir reset işlemi yürütülüyor.")
            return

        if not is_manual and not self.config.data.get("auto_ethernet_repair", True):
            self._reset_lock.release()
            logging.info("Otomatik Ethernet onarımı devre dışı (Auto Ethernet Repair = False); reset atlandı.")
            return

        adapter = self.config.data["adapter_name"]
        trigger = "Manuel" if is_manual else "Otomatik"
        restored = False
        reset_attempted = False

        try:
            if not is_manual:
                ads_pre = enumerate_adapters() if _iphlpapi else None
                is_up, bind_ip = self.get_adapter_info(adapter, adapters=ads_pre)
                if not is_up:
                    logging.info(f"Reset iptal edildi: '{adapter}' kablosu takılı değil.")
                    self.status = Status.NO_CABLE
                    return

                nic = next((d for d in (ads_pre or []) if d["name"].lower() == adapter.lower()), None)
                if not nic or self._hotspot_lock.locked():
                    return
                eth_if_index = nic["if_index"]
                rx1 = get_adapter_rx_stats(eth_if_index)
                time.sleep(1.5)
                rx2 = get_adapter_rx_stats(eth_if_index)
                if rx1 and rx2:
                    d_bytes = (rx2[0] - rx1[0]) & 0xFFFFFFFF
                    d_pkts  = (rx2[1] - rx1[1]) & 0xFFFFFFFF
                    if d_bytes >= 2048 and d_pkts >= 5:
                        logging.info(
                            f"Reset iptal edildi: '{adapter}' üzerinde aktif veri akışı algılandı "
                            f"(+{d_bytes} B, +{d_pkts} unicast paket / 1.5s)."
                        )
                        self._consecutive_failures = 0
                        self._first_failure_at     = None
                        self.status                = Status.ACTIVE
                        return

                is_up, bind_ip = self.get_adapter_info(adapter)
                if not is_up:
                    self.status = Status.NO_CABLE
                    return
                if self._raw_check(bind_ip=bind_ip):
                    logging.info("Reset iptal edildi: bağlantı yeniden kontrol sırasında kendiliğinden düzeldi.")
                    self._consecutive_failures = 0
                    self._first_failure_at     = None
                    self.status                = Status.ACTIVE
                    return

                self.status = Status.RESETTING
                if self._try_ethernet_renew(nic):
                    logging.info("Ethernet erişimi geri geldi. Fiziksel adaptör sıfırlanmadı.")
                    self.status = Status.ACTIVE
                    self._hotspot_last_check = 0.0
                    return
                # Kira yenilenirken adaptör, kablo veya kullanıcı tercihi değişmiş olabilir.
                if (not self.running or not self.is_active or
                        not self.config.data.get("auto_ethernet_repair", True) or
                        self.config.data["adapter_name"] != adapter):
                    return
                current = next((d for d in enumerate_adapters() or [] if d["name"] == nic["name"]), None)
                if not current or current["oper_status"] != 1 or current["guid"] != nic["guid"]:
                    self.status = Status.NO_CABLE
                    return

            self.status = Status.RESETTING
            reset_attempted = True
            logging.warning(f"Bağlantı kesildi. '{adapter}' adaptörü resetleniyor ({trigger})...")

            try:
                self._mid_adapter_toggle.set()
                try:
                    run_cmd(["netsh", "interface", "set", "interface", adapter, "disable"], timeout=self.NETSH_TIMEOUT, label="netsh-disable").check_returncode()
                    time.sleep(2)
                    run_cmd(["netsh", "interface", "set", "interface", adapter, "enable"], timeout=self.NETSH_TIMEOUT, label="netsh-enable").check_returncode()
                finally:
                    self._mid_adapter_toggle.clear()
            except Exception as e:
                logging.error(f"Adaptör reset komutu başarısız oldu: {e}")
                # Güvenlik: Kartın devre dışı kalmasını önlemek için kurtarma amaçlı tekrar enable dene
                try:
                    run_cmd(["netsh", "interface", "set", "interface", adapter, "enable"], timeout=self.NETSH_TIMEOUT, label="netsh-enable-recovery").check_returncode()
                except Exception as retry_error:
                    logging.error(f"Ethernet yeniden etkinleştirilemedi: {retry_error}")
                self.status = Status.PASSIVE
                return

            logging.info(f"Reset komutları tamamlandı. DHCP'den IP bekleniyor (en fazla {self.DHCP_WAIT}s)...")
            deadline = time.time() + self.DHCP_WAIT
            while time.time() < deadline:
                if self._stop_event.wait(2):
                    break
                is_up, bind_ip = self.get_adapter_info(adapter)
                if is_up and bind_ip and self._raw_check(bind_ip=bind_ip):
                    restored = True
                    break

            if restored:
                logging.info(f"DHCP alındı. Bağlantı tekrar kuruldu (IP: {bind_ip}).")
                self.status = Status.ACTIVE
            else:
                logging.warning(f"DHCP zaman aşımı ({self.DHCP_WAIT}s). IP alınamadı; ana döngü tekrar deneyecek.")
                self.status = Status.PASSIVE
        finally:
            try:
                if not is_manual and reset_attempted:
                    self._reset_streak += 1
                    delay = self.RESET_BACKOFF[min(self._reset_streak, len(self.RESET_BACKOFF) - 1)]
                    self._next_reset_allowed = time.time() + delay
                    self._backoff_logged     = False
                    if delay > 0:
                        logging.warning(f"Arka arkaya otomatik reset önleme devrede: Sonraki reset en erken {delay}s sonra yapılabilecek.")
                self._consecutive_failures = 0
                self._first_failure_at     = None
                self._set_grace("reset sonrası")
            finally:
                self._reset_lock.release()

        if restored and self.is_active and self.config.data.get("auto_hotspot_manage", True):
            if self._hotspot_last_state == "On":
                self._hotspot_needs_restart = f"'{adapter}' adaptörü resetlendi (ICS köprüsü tazeleme)"
            self.reset_hotspot_circuit()
            self.manage_hotspot(force=True)

    def get_wifi_adapter_name(self, adapters=None):
        """Fiziksel Wi-Fi bağdaştırıcısının Windows arayüz adını döndürür (Wi-Fi Direct sanal adaptörlerini hariç tutar)."""
        if adapters is None:
            adapters = enumerate_adapters()
        if adapters:
            for a in adapters:
                if a.get("if_type") == IF_TYPE_IEEE80211 and "wi-fi direct" not in (a.get("description") or "").lower():
                    name = a.get("name")
                    if name:
                        self._last_wifi_adapter_name = name
                        return name
        return self._last_wifi_adapter_name or "Wi-Fi"

    def _trigger_wifi_recovery(self, reason=None):
        """Wi-Fi kurtarmayı bekleme süresi (cooldown) ile arka plan thread'inde başlatır; ana döngüyü bloklamaz."""
        now = time.time()
        if now < self._wifi_recover_cooldown_until:
            return
        if self._wifi_recover_attempts >= self.WIFI_RECOVER_MAX_ATTEMPTS:
            return  # Vazgeçildi; Wi-Fi geri gelince (has_wifi_hardware) sayaç sıfırlanır
        if not self._wifi_recover_lock.acquire(blocking=False):
            return
        self._wifi_recover_attempts += 1
        final_try = self._wifi_recover_attempts >= self.WIFI_RECOVER_MAX_ATTEMPTS
        delay = min(60 * (2 ** min(self._wifi_recover_attempts - 1, 3)), 300)
        self._wifi_recover_cooldown_until = now + delay
        def _work():
            try:
                self.recover_wifi_hardware(reason=reason)
                if final_try and not self.has_wifi_hardware():
                    logging.error(
                        f"Wi-Fi kartı {self.WIFI_RECOVER_MAX_ATTEMPTS} kurtarma denemesine rağmen geri gelmedi "
                        "(sürücü Kod 10 / başlatılamadı). Otomatik denemeler durduruldu; bilgisayarı YENİDEN BAŞLATIN."
                    )
                    self._alert("Wi-Fi kartı çöktü", "Sürücü başlatılamıyor (Kod 10). Bilgisayarı yeniden başlatın.")
            finally:
                self._wifi_recover_lock.release()
        try:
            threading.Thread(target=_work, daemon=True).start()
        except Exception:
            self._wifi_recover_lock.release()

    def recover_wifi_hardware(self, reason=None):
        """Wi-Fi bağdaştırıcısı devre dışı kaldığında veya Kod 10 hatasına düştüğünde netsh ve gerekirse pnputil ile kurtarmayı dener."""
        try:
            wifi_name = self.get_wifi_adapter_name() or "Wi-Fi"
            extra = f" ({reason})" if reason else ""
            logging.warning(f"Otomatik Wi-Fi kurtarma devrede{extra}: '{wifi_name}' arayüzü etkinleştiriliyor...")
            res = run_cmd(["netsh", "interface", "set", "interface", wifi_name, "enable"], timeout=self.NETSH_TIMEOUT, label="netsh-wifi-recover")
            if res.returncode != 0:
                # Kod 10 / sürücü çökmesinde netsh arayüzü göremeyebilir -> sorunlu Wi-Fi PnP aygıtını yeniden başlatmayı dene
                ps_pnp = (
                    "$devs = Get-PnpDevice -Class Net -ErrorAction SilentlyContinue | "
                    "Where-Object { $_.Status -ne 'OK' -and $_.FriendlyName -match 'Wi-Fi|WiFi|Wireless|802\\.11' -and $_.FriendlyName -notmatch 'Direct' }; "
                    "foreach ($d in $devs) { pnputil /restart-device $d.InstanceId | Out-Null; Write-Output $d.FriendlyName }"
                )
                r2 = run_cmd(
                    ["powershell", "-NoLogo", "-NoProfile", "-NonInteractive",
                     "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                     "-Command", ps_pnp],
                    timeout=20, label="pnputil-wifi-recover",
                )
                restarted = _one_line(r2.stdout)
                if restarted:
                    logging.info(f"PnP Wi-Fi aygıtı yeniden başlatıldı: {restarted}")
        except Exception as e:
            logging.error(f"Wi-Fi otomatik kurtarma başarısız: {e}")

    def reset_wifi_adapter_logic(self):
        """Wi-Fi adaptörünü güvenle devre dışı bırakıp tekrar etkinleştirir."""
        if not self._reset_lock.acquire(blocking=False):
            logging.info("Wi-Fi reset isteği atlandı: başka bir reset işlemi yürütülüyor.")
            return
        wifi_name = self.get_wifi_adapter_name() or "Wi-Fi"
        try:
            logging.warning(f"'{wifi_name}' Wi-Fi adaptörü manuel olarak yeniden başlatılıyor...")
            self._stop_hotspot_ps()
            self._mid_adapter_toggle.set()
            try:
                r1 = run_cmd(["netsh", "interface", "set", "interface", wifi_name, "disable"], timeout=self.NETSH_TIMEOUT, label="netsh-wifi-disable")
                time.sleep(2)
                r2 = run_cmd(["netsh", "interface", "set", "interface", wifi_name, "enable"], timeout=self.NETSH_TIMEOUT, label="netsh-wifi-enable")
            finally:
                self._mid_adapter_toggle.clear()
            if r1.returncode != 0 or r2.returncode != 0:
                # Arayüz görünmüyor (örn. Kod 10): netsh işe yaramaz -> PnP aygıtını yeniden başlatmayı dene
                logging.warning(f"'{wifi_name}' arayüzü netsh ile yönetilemedi; PnP aygıt kurtarması deneniyor...")
                self._wifi_recover_attempts = 0
                self.recover_wifi_hardware(reason="manuel Wi-Fi reset")
            for _ in range(16):
                time.sleep(0.5)
                if self.has_wifi_hardware():
                    break
            if self.has_wifi_hardware():
                logging.info(f"'{wifi_name}' Wi-Fi adaptörü başarıyla yeniden başlatıldı.")
            else:
                logging.error(f"'{wifi_name}' Wi-Fi adaptörü yeniden başlatıldıktan sonra geri gelmedi (sürücü hatası olabilir; bilgisayarı yeniden başlatın).")
                self._alert("Wi-Fi geri gelmedi", "Wi-Fi kartı yeniden başlatılamadı. Bilgisayarı yeniden başlatın.")
                return
            self.reset_hotspot_circuit()
            if self.is_active and self.config.data.get("auto_hotspot_manage", True):
                self.manage_hotspot(force=True)
        except Exception as e:
            logging.error(f"Wi-Fi adaptör reset hatası: {e}")
            try:
                run_cmd(["netsh", "interface", "set", "interface", wifi_name, "enable"], timeout=self.NETSH_TIMEOUT, label="netsh-wifi-enable-recovery")
            except Exception:
                pass
        finally:
            self._reset_lock.release()

    def restart_hotspot(self, reason="Manual restart by user", wait=False):
        """Mobil Etkin Noktayı (Hotspot) ve ICS internet paylaşım köprüsünü yeniden başlatır."""
        self.reset_hotspot_circuit()
        self._hotspot_needs_restart = reason
        self.manage_hotspot(force=True, wait=wait)

    def _monitor_tick(self):
        if not self._active.is_set():
            self.status = Status.PAUSED
            self._cable_unplugged_logged = False
            self._consecutive_failures   = 0
            self._first_failure_at       = None
            return

        if self._reset_lock.locked():
            return

        adapter = self.config.data["adapter_name"]
        adapters = enumerate_adapters() if _iphlpapi else None
        is_up, eth_ip = self.get_adapter_info(adapter, adapters=adapters)

        if not is_up:
            self.status = Status.NO_CABLE
            if not self._cable_unplugged_logged:
                if adapters is not None and not any(d["name"].lower() == adapter.lower() for d in adapters):
                    eths = [d["name"] for d in adapters if d["if_type"] == IF_TYPE_ETHERNET_CSMACD and d["oper_status"] == 1 and d["ipv4"]]
                    hint = f" Bağlı Ethernet adaptörleri: {', '.join(eths)} — Settings'ten doğru adaptörü seçin." if eths else ""
                    logging.warning(f"'{adapter}' adlı ağ adaptörü sistemde bulunamadı (adı değişmiş veya USB/dock adaptörü çıkarılmış olabilir).{hint}")
                else:
                    logging.info(f"Ethernet kablosu takılı değil veya '{adapter}' devre dışı. Ethernet onarımı ve hotspot duraklatıldı.")
                self._cable_unplugged_logged = True
            self._consecutive_failures = 0
            self._first_failure_at     = None
            self._healthy_since        = None
            self._maintain_wifi_independent(adapters=adapters)
            return

        if self._cable_unplugged_logged:
            logging.info(f"Ethernet kablosu takıldı ('{adapter}'). İzleme sürdürülüyor.")
            self._cable_unplugged_logged = False

        connected = self.is_connected(bind_ip=eth_ip)
        now = time.time()

        if connected:
            if self._consecutive_failures or self._first_failure_at:
                outage = int(now - self._first_failure_at) if self._first_failure_at else 0
                logging.info(f"Bağlantı reset gerekmeden kendiliğinden düzeldi (~{outage}s kesinti sonrasında).")
                self._hotspot_last_check = 0.0
            self._consecutive_failures = 0
            self._first_failure_at     = None
            if self._healthy_since is None:
                self._healthy_since = now
            if self._reset_streak and now - self._healthy_since >= self.STABLE_RESET_CLEAR:
                self._reset_streak       = 0
                self._next_reset_allowed = 0.0
            self.manage_hotspot(adapters=adapters)
            return

        # Baglanti yok
        self._healthy_since = None
        if self._first_failure_at is None:
            self._first_failure_at = now
        self._maintain_wifi_independent(adapters=adapters)

        if now < self._grace_until:
            # Koruma suresinde log basma
            return

        if not self.config.data.get("auto_ethernet_repair", True):
            self._consecutive_failures = 0
            diag, _ = self._diagnose_failure(adapter, adapters=adapters)
            self._log_throttled(
                "eth_nofail",
                logging.WARNING,
                f"İnternet bağlantısı yok (Auto Ethernet Repair kapalı). Durum: {diag}",
                every=120,
            )
            return

        self._consecutive_failures += 1
        n = self._consecutive_failures
        diag, gw_alive = self._diagnose_failure(adapter, adapters=adapters)
        req_fails = self.FAILS_BEFORE_RESET_GW_ALIVE if gw_alive else self.FAILS_BEFORE_RESET
        if n <= req_fails:
            logging.warning(f"İnternet bağlantısı kurulamadı ({n}/{req_fails}). Durum: {diag}")
        else:
            self._log_throttled("eth_nofail", logging.WARNING, f"İnternet bağlantısı hala yok ({n}. ardışık başarısız kontrol). Durum: {diag}", every=120)

        if n < req_fails:
            return

        if now < self._next_reset_allowed:
            remaining = int(self._next_reset_allowed - now)
            if not self._backoff_logged:
                logging.warning(f"Reset fırtınası koruması: {remaining}s bekleniyor. Süre bitince bağlantı hala yoksa reset atılacak.")
                self._backoff_logged = True
            return

        threading.Thread(target=self.reset_adapter_logic, daemon=True).start()

    def run(self):
        logging.info("=== İZLEME BAŞLATILDI ===")

        if self._active.is_set():
            startup_delay = self.config.data.get("startup_delay", 15)
            logging.info(f"Ethernet bağlantısının oturması bekleniyor (en fazla {startup_delay}s)...")
            t0       = time.time()
            deadline = t0 + startup_delay
            ready    = False
            is_up, eth_ip = False, None

            while self._running.is_set() and self._active.is_set() and time.time() < deadline:
                is_up, eth_ip = self.get_adapter_info()
                if is_up and eth_ip and self._raw_check(bind_ip=eth_ip):
                    logging.info(f"Ethernet hazır ve internete bağlı (IP: {eth_ip}).")
                    ready = True
                    break
                self._stop_event.wait(1.0)

            if not ready and self._active.is_set():
                logging.warning(f"Ethernet {startup_delay}s içinde hazır olamadı; izleme döngüsüne geçiliyor.")
        else:
            logging.info("Tüm modüller kapalı olduğu için izleme pasif (bekleme) durumunda başlatıldı.")

        while self._running.is_set():
            try:
                self._monitor_tick()
            except Exception as e:
                logging.exception(f"İzleme döngüsünde beklenmeyen hata: {e}")
            if self.on_tick:
                try:
                    self.on_tick()
                except Exception:
                    pass

            interval = self.config.data["check_interval"]
            sleep_start = time.time()
            woken = self._wake_event.wait(timeout=interval)
            if self._stop_event.is_set():
                break
            if woken:
                self._wake_event.clear()
                continue
            gap = time.time() - sleep_start
            if gap > max(40, interval * 4):
                logging.warning(f"Sistem uykudan/bekleme modundan döndü (~{int(gap)}s kesinti). Hotspot ve ağ durumu yeniden doğrulanacak.")
                self.reset_hotspot_circuit()
                self._hotspot_dns_verified = False
                self._set_grace("uykudan dönüş")

        self._close_wlan_handle()
        logging.info("=== İZLEME DURDURULDU ===")

def is_windows_light_taskbar():
    """Windows görev çubuğu açık tema kullanıyorsa True, koyu tema kullanıyorsa False döndürür."""
    try:
        import winreg
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            val, _ = winreg.QueryValueEx(key, "SystemUsesLightTheme")
            return val == 1
    except Exception:
        return False

# ==============================================================================
# 7. UI APP
# ==============================================================================
class ITUApp:
    def __init__(self, config=None):
        self.config     = config or Config()
        self.worker     = NetworkWorker(self.config)
        self.window     = None
        self.icon_photo = None
        self.app_icon_img    = None
        self.tray_img        = None
        self._has_icon_asset = False
        self.tray_icon       = None
        self._advanced_visible = False
        self._module_vars      = {}
        self._module_switches  = []
        self._settings_win     = None
        self._settings_hicon   = None
        self._action_busy      = False
        self._ui_loop_id       = None
        self._last_ui_status   = None
        self._window_visible   = False

        self.load_raw_assets()

        if self.config.data["auto_start"]:
            threading.Thread(
                target=self.manage_task_scheduler, args=(True,), daemon=True
            ).start()

        self.worker.on_alert = self._notify
        self.worker.on_tick  = self._update_tray_title
        self._last_tray_title = None
        threading.Thread(target=self.worker.run, daemon=True).start()

        self.tray_icon = pystray.Icon(
            "ITU_Net", self.tray_img, "ITU Net Assistant",
            menu=pystray.Menu(
                item("Open Dashboard", self._tray_open, default=True),
                pystray.Menu.SEPARATOR,
                item("Restart Ethernet", self._tray_reset_eth),
                item("Restart Wi-Fi", self._tray_reset_wifi),
                item("Restart Hotspot", self._tray_restart_hotspot),
                pystray.Menu.SEPARATOR,
                item("Exit Program", self._tray_exit),
            )
        )
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def _ui_call(self, fn):
        if self.window:
            try:
                self.window.after(0, fn)
                return True
            except Exception:
                return False
        return False

    def _tray_open(self, *_):
        self._ui_call(self._bring_to_front)

    def _tray_reset_eth(self, *_):
        if not self._ui_call(self.handle_reset_ethernet):
            threading.Thread(
                target=self.worker.reset_adapter_logic, args=(True,), daemon=True
            ).start()

    def _tray_reset_wifi(self, *_):
        if not self._ui_call(self.handle_reset_wifi):
            threading.Thread(
                target=self.worker.reset_wifi_adapter_logic, daemon=True
            ).start()

    def _tray_restart_hotspot(self, *_):
        if not self._ui_call(lambda: self.handle_restart_hotspot("Manual restart from system tray")):
            threading.Thread(
                target=self.worker.restart_hotspot, args=("Manual restart from system tray",), daemon=True
            ).start()

    def _notify(self, title, message):
        """Windows tepsi bildirimi (worker thread'inden çağrılabilir)."""
        try:
            if self.tray_icon:
                self.tray_icon.notify(message, title)
        except Exception as e:
            logging.debug(f"Tepsi bildirimi gösterilemedi: {e}")

    def _update_tray_title(self):
        """Tepsi ipucunu durumla günceller (yalnızca değiştiğinde; worker thread'inden çağrılır)."""
        if not self.tray_icon:
            return
        if not self.worker.is_active:
            title = "ITU Net Assistant - Passive"
        else:
            title = f"ITU Net Assistant - {self.worker.status.value}"
            hs = self.worker.hotspot_summary() if self.worker.status == Status.ACTIVE else None
            if hs:
                title += f" ({hs})"
        title = title[:127]
        if title != self._last_tray_title:
            self._last_tray_title = title
            try:
                self.tray_icon.title = title
            except Exception:
                pass

    def _tray_exit(self, *_):
        self.exit_app()

    def _bring_to_front(self):
        self._window_visible = True
        self.window.deiconify()
        try:
            if self.window.state() == "iconic":
                self.window.state("normal")
        except Exception:
            pass
        self.window.lift()
        self.window.focus_force()
        _resume_ctk_dpi_watch(self.window)
        self._start_ui_loop()

    def load_raw_assets(self):
        for path in [find_asset("icon.png"), find_asset("icon.ico")]:
            if path and os.path.exists(path):
                try:
                    with Image.open(path) as pil_img:
                        self.app_icon_img = pil_img.convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
                        self._has_icon_asset = True
                    self.tray_img = self._get_tray_image()
                    return
                except Exception:
                    pass
        self._fallback_tray_img()

    def _fallback_tray_img(self):
        img = Image.new("RGB", (64, 64), (0, 120, 215))
        ImageDraw.Draw(img).text((10, 20), "ITU", fill="white")
        self.app_icon_img = img
        self.tray_img = img
        self._has_icon_asset = False

    def _make_monochrome_icon(self, base_img, light_taskbar=False):
        rgba = base_img.convert("RGBA")
        alpha = rgba.getchannel("A")
        rgb = (0, 0, 0) if light_taskbar else (255, 255, 255)
        mono = Image.new("RGBA", rgba.size, (*rgb, 0))
        mono.putalpha(alpha)
        return mono

    def _get_tray_image(self):
        if self.config.data.get("monochrome_tray_icon", False) and self._has_icon_asset and self.app_icon_img:
            return self._make_monochrome_icon(self.app_icon_img, is_windows_light_taskbar())
        return self.app_icon_img

    def _apply_tray_icon(self):
        self.tray_img = self._get_tray_image()
        if self.tray_icon and self.tray_img:
            try:
                self.tray_icon.icon = self.tray_img
            except Exception as e:
                logging.warning(f"Sistem tepsisi ikonu güncellenemedi: {e}")

    def manage_task_scheduler(self, enabled):
        task_name = "ITUNetAssistant"
        try:
            if enabled:
                # schtasks /create varsayılanları dizüstünde tehlikeli: pildeyken başlatmaz, şarj kablosu
                # çekilince uygulamayı öldürür ve 72 saatte bir sonlandırır. Ayarları açıkça veriyoruz.
                def q(v):
                    return "'" + str(v).replace("'", "''") + "'"
                exe = os.path.abspath(sys.executable)
                if getattr(sys, "frozen", False):
                    arg = "--background"
                else:
                    arg = f'"{os.path.abspath(sys.argv[0])}" --background'
                user = os.environ.get("USERNAME", "")
                domain = os.environ.get("USERDOMAIN", "")
                user_id = f"{domain}\\{user}" if domain and user else user
                ps = (
                    "$ErrorActionPreference = 'Stop'; "
                    f"$a = New-ScheduledTaskAction -Execute {q(exe)} -Argument {q(arg)} -WorkingDirectory {q(BASE_DIR)}; "
                    f"$t = New-ScheduledTaskTrigger -AtLogOn -User {q(user_id)}; "
                    f"$p = New-ScheduledTaskPrincipal -UserId {q(user_id)} -LogonType Interactive -RunLevel Highest; "
                    "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
                    "-ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable; "
                    f"Register-ScheduledTask -TaskName {q(task_name)} -Action $a -Trigger $t -Principal $p -Settings $s -Force | Out-Null"
                )
                result = run_cmd(
                    ["powershell", "-NoLogo", "-NoProfile", "-NonInteractive",
                     "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-Command", ps],
                    timeout=40, label="task-register",
                )
                if result.returncode == 0:
                    logging.info("Görev Zamanlayıcı başlangıç kaydı güncellendi.")
            else:
                result = run_cmd(
                    ["schtasks", "/delete", "/tn", task_name, "/f"],
                    timeout=20, label="schtasks-delete",
                )
                if result.returncode == 0:
                    logging.info("Görev Zamanlayıcı başlangıç kaydı kaldırıldı.")
        except Exception as e:
            logging.error(f"Görev Zamanlayıcı hatası: {e}")

    def show_dashboard(self, silent=False):
        if self.window:
            if not silent:
                self._bring_to_front()
            return

        ctk.set_appearance_mode("dark")
        self.window = ctk.CTk()
        self.window.title("ITU Net Assistant")
        self.window.geometry("390x475")
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self.hide_dashboard)

        if os.path.exists(ICON_ICO_PATH):
            try:
                self.window.iconbitmap(ICON_ICO_PATH)
            except Exception:
                pass

        if self.app_icon_img:
            self.icon_photo = ImageTk.PhotoImage(self.app_icon_img)
            try:
                self.window.wm_iconphoto(True, self.icon_photo)
            except Exception:
                pass

        # --- UI ---
        ctk.CTkLabel(
            self.window, text="DASHBOARD", font=("Arial", 18, "bold")
        ).pack(pady=(12, 2))

        self.status_lbl = ctk.CTkLabel(
            self.window,
            text=f"Status: {self.worker.status.value}",
            font=("Arial", 14, "bold"),
        )
        self.status_lbl.pack(pady=(0, 6))

        # Ana Aç / Kapa Butonları
        self.btn_act = ctk.CTkButton(
            self.window, text="ACTIVATE ALL", fg_color="green", hover_color="#2e7d32",
            width=220, height=28, font=("Arial", 11, "bold"), command=self.handle_act
        )
        self.btn_act.pack(pady=2)

        self.btn_deact = ctk.CTkButton(
            self.window, text="DEACTIVATE ALL", fg_color="#911", hover_color="#711",
            width=220, height=28, font=("Arial", 11, "bold"), command=self.handle_deact
        )
        self.btn_deact.pack(pady=2)

        # Gelişmiş Modüller Toggle Butonu (Kırmızı butonun hemen altında)
        self.btn_toggle_adv = ctk.CTkButton(
            self.window, text="▼ Advanced", width=220, height=26,
            fg_color="#2b2d30", hover_color="#3c3f41", command=self.toggle_advanced
        )
        self.btn_toggle_adv.pack(pady=(4, 2))

        # Gelişmiş Modüller Paneli (İlk başta pack edilmez)
        self.adv_frame = ctk.CTkFrame(self.window, fg_color="#1e2022", corner_radius=8)
        self._setup_advanced_modules(self.adv_frame)

        # Manuel İşlemler (Advanced'in altında)
        self.lbl_manual = ctk.CTkLabel(
            self.window, text="--- Manual Actions ---", font=("Arial", 11, "bold"), text_color="#aaa"
        )
        self.lbl_manual.pack(pady=(8, 4))

        self.btn_reset_eth = ctk.CTkButton(
            self.window, text="Restart Ethernet Adapter", width=190, height=26, command=self.handle_reset_ethernet
        )
        self.btn_reset_eth.pack(pady=2)

        self.btn_reset_wifi = ctk.CTkButton(
            self.window, text="Restart Wi-Fi Adapter", width=190, height=26, command=self.handle_reset_wifi
        )
        self.btn_reset_wifi.pack(pady=2)

        self.btn_restart_hotspot = ctk.CTkButton(
            self.window, text="Restart Mobile Hotspot", width=190, height=26, command=self.handle_restart_hotspot
        )
        self.btn_restart_hotspot.pack(pady=2)

        # Alt Butonlar (Logs, Settings, Exit)
        self.util_frame = ctk.CTkFrame(self.window, fg_color="transparent")
        self.util_frame.pack(pady=(8, 2))

        ctk.CTkButton(
            self.util_frame, text="Open Logs", width=105, height=26,
            fg_color="gray", hover_color="#666", command=self.handle_open_logs
        ).pack(side="left", padx=5)

        ctk.CTkButton(
            self.util_frame, text="Settings", width=105, height=26,
            fg_color="#444", hover_color="#555", command=self.open_settings
        ).pack(side="left", padx=5)

        ctk.CTkButton(
            self.window, text="Exit Program", width=220, height=26,
            fg_color="#611", hover_color="#811", command=self.exit_app
        ).pack(pady=(2, 6))

        if silent:
            self._window_visible = False
            self.window.withdraw()
        else:
            self._window_visible = True
            self._ui_loop_id = self.window.after(100, self.update_ui_loop)

        self.window.mainloop()

    def toggle_advanced(self):
        self._advanced_visible = not self._advanced_visible
        if self._advanced_visible:
            self.adv_frame.pack(before=self.lbl_manual, fill="x", padx=18, pady=(4, 6))
            self.btn_toggle_adv.configure(text="▲ Advanced")
            self.window.geometry("390x750")
        else:
            self.adv_frame.pack_forget()
            self.btn_toggle_adv.configure(text="▼ Advanced")
            self.window.geometry("390x475")

    def _setup_advanced_modules(self, parent):
        self._module_switches = []
        modules = [
            (
                "Auto Ethernet Repair",
                "Automatically repairs/resets Ethernet if the connection drops.",
                "auto_ethernet_repair"
            ),
            (
                "Wi-Fi D0 Sleep Guard",
                "Prevents PCIe sleep (RTD3) and keeps the Wi-Fi radio awake.",
                "wifi_sleep_guard"
            ),
            (
                "Auto Hotspot Monitor",
                "Keeps Mobile Hotspot on and verifies internet sharing (ICS).",
                "auto_hotspot_manage"
            ),
            (
                "Auto Wi-Fi Recovery",
                "Re-enables the Wi-Fi adapter if it freezes or throws Code 10.",
                "auto_wifi_recovery"
            ),
        ]

        for title, desc, key in modules:
            row = ctk.CTkFrame(parent, fg_color="transparent")
            row.pack(fill="x", padx=10, pady=2)

            var = ctk.BooleanVar(value=bool(self.config.data.get(key, True)))
            self._module_vars[key] = var

            def make_cmd(k, v):
                return lambda: self._on_module_toggle(k, v)

            sw = ctk.CTkSwitch(
                row,
                text=title,
                font=("Arial", 11, "bold"),
                width=40,
                height=20,
                variable=var,
                command=make_cmd(key, var),
            )
            sw.pack(anchor="w")
            self._module_switches.append(sw)

            lbl = ctk.CTkLabel(
                row,
                text=desc,
                font=("Arial", 10),
                text_color="#8c929c",
                justify="left",
            )
            lbl.pack(anchor="w", padx=(32, 0), pady=(0, 1))

    def _on_module_toggle(self, key, var):
        val = var.get()
        self.config.data[key] = val
        try:
            self.config.save()
            logging.info(f"Modül ayarı güncellendi: '{key}' = {val}")
        except Exception as e:
            logging.error(f"Modül ayarı kaydedilemedi: {e}")

        if key == "auto_hotspot_manage" and val:
            self.worker.reset_hotspot_circuit()

        # Tüm modüller kapalıysa sistemi pasife al; en az biri açıksa aktif et
        any_enabled = any(self.config.data.get(k, False) for k in NetworkWorker.MODULE_KEYS)
        was_active = self.worker.is_active
        self.worker.is_active = any_enabled
        if any_enabled and not was_active:
            if self.worker.status == Status.PAUSED:
                self.worker.status = Status.INITIALIZING
            self.worker.wake()
        self._refresh_status_label()

    def _start_ui_loop(self):
        self._stop_ui_loop()
        self.update_ui_loop()

    def _stop_ui_loop(self):
        if self._ui_loop_id is not None and self.window:
            try:
                self.window.after_cancel(self._ui_loop_id)
            except Exception:
                pass
            self._ui_loop_id = None

    def _refresh_status_label(self):
        if not self.window:
            return
        any_enabled = any(self.config.data.get(k, False) for k in NetworkWorker.MODULE_KEYS)
        if not self.worker.is_active or not any_enabled:
            status_text = "Status: Passive (All Modules Off)"
            color = "gray"
        else:
            status    = self.worker.status
            color_map = {
                Status.ACTIVE      : "green",
                Status.RESETTING   : "orange",
                Status.PASSIVE     : "gray",
                Status.NO_CABLE    : "#d19a66",
                Status.PAUSED      : "gray",
                Status.INITIALIZING: "white",
            }
            status_text = f"Status: {status.value}"
            color = color_map.get(status, "white")
            hs = self.worker.hotspot_summary() if status == Status.ACTIVE else None
            if hs:
                status_text = f"Status: Active ({hs})"
                color = "#e5c07b"
        new_state = (status_text, color)
        if new_state != self._last_ui_status:
            self.status_lbl.configure(text=status_text, text_color=color)
            self._last_ui_status = new_state

    def update_ui_loop(self):
        self._ui_loop_id = None
        if not self.window or not self._window_visible:
            return
        self._refresh_status_label()
        self._ui_loop_id = self.window.after(1000, self.update_ui_loop)

    def _set_actions_busy(self, busy, active_btn=None, busy_text=""):
        self._action_busy = busy
        widgets = [
            self.btn_act,
            self.btn_deact,
            self.btn_reset_eth,
            self.btn_reset_wifi,
            self.btn_restart_hotspot,
            *self._module_switches,
        ]
        state = "disabled" if busy else "normal"
        for w in widgets:
            if w:
                try:
                    w.configure(state=state)
                except Exception:
                    pass
        if busy and active_btn:
            try:
                active_btn.configure(text=busy_text)
            except Exception:
                pass

    def _on_action_finished(self, btn, orig_text):
        if btn:
            try:
                btn.configure(text=orig_text)
            except Exception:
                pass
        self._set_actions_busy(False)
        self._refresh_status_label()

    def handle_act(self):
        if self._action_busy:
            return
        self.worker.reset_hotspot_circuit()
        was_active = self.worker.is_active
        self.worker.is_active = True
        if not was_active or self.worker.status == Status.PAUSED:
            self.worker.status = Status.INITIALIZING
        for key, var in self._module_vars.items():
            var.set(True)
            self.config.data[key] = True
        try:
            self.config.save()
        except Exception:
            pass
        self.worker.wake()
        self._refresh_status_label()

    def handle_deact(self):
        if self._action_busy:
            return
        self.worker.is_active = False
        for key, var in self._module_vars.items():
            var.set(False)
            self.config.data[key] = False
        try:
            self.config.save()
        except Exception:
            pass
        self._refresh_status_label()

    def handle_reset_ethernet(self):
        if self._action_busy:
            return
        self._set_actions_busy(True, self.btn_reset_eth, "Resetting Ethernet...")
        def work():
            try:
                self.worker.reset_adapter_logic(True)
            finally:
                self._ui_call(lambda: self._on_action_finished(self.btn_reset_eth, "Restart Ethernet Adapter"))
        threading.Thread(target=work, daemon=True).start()

    def handle_reset_wifi(self):
        if self._action_busy:
            return
        self._set_actions_busy(True, self.btn_reset_wifi, "Resetting Wi-Fi...")
        def work():
            try:
                self.worker.reset_wifi_adapter_logic()
            finally:
                self._ui_call(lambda: self._on_action_finished(self.btn_reset_wifi, "Restart Wi-Fi Adapter"))
        threading.Thread(target=work, daemon=True).start()

    def handle_restart_hotspot(self, reason="Manual restart by user"):
        if self._action_busy:
            return
        self._set_actions_busy(True, self.btn_restart_hotspot, "Restarting Hotspot...")
        def work():
            try:
                self.worker.restart_hotspot(reason, wait=True)
            finally:
                self._ui_call(lambda: self._on_action_finished(self.btn_restart_hotspot, "Restart Mobile Hotspot"))
        threading.Thread(target=work, daemon=True).start()

    def handle_open_logs(self):
        try:
            os.startfile(LOG_PATH)
        except OSError as e:
            logging.error(f"Log dosyası açılamadı: {e}")

    def _close_settings_win(self):
        win = self._settings_win
        self._settings_win = None
        if win is not None:
            try:
                if win.winfo_exists():
                    win.destroy()
            except Exception:
                pass

    def open_settings(self):
        if self._settings_win is not None:
            try:
                if self._settings_win.winfo_exists():
                    self._settings_win.deiconify()
                    if self._settings_win.state() == "iconic":
                        self._settings_win.state("normal")
                    self._settings_win.lift()
                    self._settings_win.focus_force()
                    return
            except Exception:
                pass
            self._settings_win = None

        win = ctk.CTkToplevel(self.window)
        self._settings_win = win
        win.title("Settings")
        w, h = 360, 440
        try:
            self.window.update_idletasks()
            px = self.window.winfo_x() + max(0, (self.window.winfo_width() - w) // 2)
            py = self.window.winfo_y() + max(0, (self.window.winfo_height() - h) // 2)
            win.geometry(f"{w}x{h}+{px}+{py}")
        except Exception:
            win.geometry(f"{w}x{h}")
        win.resizable(False, False)
        win.transient(self.window)
        win.protocol("WM_DELETE_WINDOW", self._close_settings_win)

        if os.path.exists(ICON_ICO_PATH):
            try:
                ico_abs = os.path.abspath(ICON_ICO_PATH)
                def _safe_set_ico():
                    try:
                        if win.winfo_exists():
                            win.iconbitmap(ico_abs)
                    except Exception:
                        pass
                win._windows_set_titlebar_icon = _safe_set_ico
                _safe_set_ico()
                win.after(250, _safe_set_ico)
                win.after(600, _safe_set_ico)
                win.update_idletasks()
                hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
                if not self._settings_hicon:
                    self._settings_hicon = ctypes.windll.user32.LoadImageW(None, ico_abs, 1, 0, 0, 0x10 | 0x40)
                if self._settings_hicon and hwnd:
                    ctypes.windll.user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, self._settings_hicon)
                    ctypes.windll.user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, self._settings_hicon)
            except Exception:
                pass
        if self.icon_photo:
            try:
                win.wm_iconphoto(True, self.icon_photo)
            except Exception:
                pass

        current_adapter = self.config.data["adapter_name"]
        virtual_kw = (
            "wi-fi direct", "loopback", "vmware", "virtualbox", "hyper-v",
            "pangp", "vpn", "tap-windows", "wintun", "wireguard", "tailscale",
            "zerotier", "bluetooth", "tunnel", "teredo", "isatap", "miniport",
        )
        label_to_name = {}
        display_choices = []
        current_display = current_adapter
        for a in (enumerate_adapters() or []):
            name = (a.get("name") or "").strip()
            desc = (a.get("description") or "").strip()
            desc_l = desc.lower()
            if not name:
                continue
            is_saved = (name.lower() == current_adapter.lower())
            if not is_saved:
                if a.get("if_type") != IF_TYPE_ETHERNET_CSMACD:
                    continue
                if any(kw in desc_l for kw in virtual_kw):
                    continue
            label = f"{name} — {desc}" if desc else name
            if label not in label_to_name:
                label_to_name[label] = name
                display_choices.append(label)
            if is_saved:
                current_display = label

        if current_display not in display_choices:
            label_to_name[current_display] = current_adapter
            display_choices.insert(0, current_display)
        elif display_choices[0] != current_display:
            display_choices.remove(current_display)
            display_choices.insert(0, current_display)

        fields = {}
        ctk.CTkLabel(win, text="Ethernet Adapter:").pack(pady=(10, 0))
        adapter_cb = ctk.CTkComboBox(win, width=300, values=display_choices)
        adapter_cb.set(current_display)
        adapter_cb.pack()
        fields["adapter_name"] = adapter_cb

        schema = [
            ("Check Interval (s, min 3):", "check_interval"),
            ("Startup Delay (s):",         "startup_delay"),
            ("Log Max Size (MB):",         "log_max_mb"),
        ]
        for label_text, key in schema:
            ctk.CTkLabel(win, text=label_text).pack(pady=(5, 0))
            ent = ctk.CTkEntry(win, width=200)
            ent.insert(0, str(self.config.data[key]))
            ent.pack()
            fields[key] = ent

        auto_var = ctk.BooleanVar(value=self.config.data["auto_start"])
        ctk.CTkCheckBox(win, text="Start with Windows", variable=auto_var).pack(pady=(12, 4))

        mono_tray_var = ctk.BooleanVar(value=self.config.data.get("monochrome_tray_icon", False))
        ctk.CTkCheckBox(win, text="Monochrome Tray Icon (Auto Theme)", variable=mono_tray_var).pack(pady=(4, 10))

        error_lbl = ctk.CTkLabel(win, text="", text_color="red", wraplength=320)
        error_lbl.pack(pady=(0, 4))

        def save(_event=None):
            try:
                new_data = {}
                raw_selected = fields["adapter_name"].get().strip()
                raw_adapter = label_to_name.get(raw_selected, raw_selected.split(" — ", 1)[0].strip())
                if not raw_adapter:
                    raise ValueError("Ethernet Adapter cannot be empty.")
                new_data["adapter_name"] = raw_adapter

                limits = {
                    "check_interval": (3, 300, "Check Interval must be between 3 and 300 seconds."),
                    "startup_delay" : (1, 120, "Startup Delay must be between 1 and 120 seconds."),
                    "log_max_mb"    : (1, 100, "Log Max Size must be between 1 and 100 MB."),
                }
                for key, (min_v, max_v, err_msg) in limits.items():
                    raw = fields[key].get().strip()
                    try:
                        val = int(raw)
                    except ValueError:
                        raise ValueError(f"'{key}' must be a whole number.")
                    if val < min_v or val > max_v:
                        raise ValueError(err_msg)
                    new_data[key] = val

                new_data["auto_start"] = auto_var.get()
                new_data["monochrome_tray_icon"] = mono_tray_var.get()

                old_adapter    = self.config.data.get("adapter_name", "")
                old_interval   = self.config.data.get("check_interval")
                old_log_mb     = self.config.data.get("log_max_mb")
                old_auto_start = self.config.data.get("auto_start")

                self.config.data.update(new_data)
                self.config.save()
                self._apply_tray_icon()

                if new_data["log_max_mb"] != old_log_mb:
                    self.worker.setup_logging()
                if new_data["adapter_name"].lower() != old_adapter.lower():
                    self.worker.on_adapter_changed()
                if new_data["adapter_name"].lower() != old_adapter.lower() or new_data["check_interval"] != old_interval:
                    self.worker.wake()

                logging.info(f"Ayarlar güncellendi: {new_data}")
                if new_data["auto_start"] != old_auto_start:
                    threading.Thread(
                        target=self.manage_task_scheduler,
                        args=(new_data["auto_start"],),
                        daemon=True
                    ).start()
                self._close_settings_win()
            except ValueError as e:
                error_lbl.configure(text=str(e))
            except OSError as e:
                error_lbl.configure(text=f"Failed to save settings: {e}")

        ctk.CTkButton(win, text="Save & Apply", command=save, fg_color="green").pack(pady=8)
        win.bind("<Escape>", lambda _e: self._close_settings_win())
        win.bind("<Return>", save)
        win.lift()
        win.focus_force()

    def hide_dashboard(self):
        self._window_visible = False
        self._stop_ui_loop()
        self._close_settings_win()
        if self.window:
            self.window.withdraw()

    def exit_app(self, *_):
        logging.info("Çıkış yapılıyor...")
        self.worker.running = False
        # Adaptör tam disable -> enable arasındaysa kartın devre dışı kalmaması için kısa süre bekle
        if self.worker._mid_adapter_toggle.is_set():
            deadline = time.time() + 6.0
            while self.worker._mid_adapter_toggle.is_set() and time.time() < deadline:
                time.sleep(0.1)
        self.tray_icon.stop()
        if self.window:
            if threading.current_thread() is threading.main_thread():
                self._finish_exit()
            else:
                self.window.after(0, self._finish_exit)

    def _finish_exit(self):
        if self._settings_hicon:
            try:
                ctypes.windll.user32.DestroyIcon(self._settings_hicon)
            except Exception:
                pass
            self._settings_hicon = None
        if self.window:
            self.window.quit()
            self.window.destroy()
            self.window = None

# ==============================================================================
# 8. STARTUP BANNER
# ==============================================================================
def log_startup_banner(config):
    logging.info("=" * 70)
    logging.info(f"ITU Net Assistant v{APP_VERSION} başlatıldı")
    logging.info(f"İzlenen Adaptör: '{config.data['adapter_name']}' | Kontrol Aralığı: {config.data['check_interval']}s")

# ==============================================================================
# ENTRY POINT
# ==============================================================================
if __name__ == "__main__":
    if not check_single_instance():
        sys.exit()

    config = Config()
    setup_logging(config.data["log_max_mb"])
    log_startup_banner(config)
    configure_hotspot_registry()

    atexit.register(lambda: logging.info("Program kapandı."))

    app           = ITUApp(config)
    is_background = "--background" in sys.argv
    app.show_dashboard(silent=is_background)

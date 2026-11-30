#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MAR JFM  -  Magical Adorable Rainbows Junk File Manager  (^._.^)

ดับเบิลคลิกไฟล์นี้ (.pyw) เพื่อเปิดแอป ไม่ต้องติดตั้งอะไรเพิ่ม (ใช้แค่ Python มาตรฐาน)
แอปจะเปิดหน้าต่างเว็บในเครื่อง (Chrome ก่อน ถ้าไม่มีใช้ Edge) ที่ 127.0.0.1 พอร์ตสุ่ม

หลักการ: สแกนก่อน (อ่านอย่างเดียว) แล้วค่อยลบเมื่อคุณกดเอง
  - ล้างได้เลย    : temp/cache ที่ระบบสร้างใหม่ได้เอง
  - เศษที่ตรวจเจอ : เศษแอปที่ถอนแล้ว / เศษ VM  -> ย้ายเข้า quarantine (กู้คืนได้) หรือลบจริง
  - ที่ไม่แน่ใจ     : อยู่ในรายงาน .md บน Desktop ให้ตัดสินใจเอง
ตัวเลือกสำหรับทดสอบ: --no-browser  --port N  --token T
"""
import ctypes
import glob
import hashlib
import heapq
import http.server
import json
import os
import re
import secrets
import shutil
import socketserver
import stat
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from datetime import datetime
from urllib.parse import parse_qs, urlparse

try:
    import winreg
except ImportError:  # ไม่ใช่ Windows
    winreg = None

APP_NAME = "MAR JFM"
VERSION = "1.0.0"
IS_WIN = os.name == "nt"
J = os.path.join
DAY = 86400
GB = 1024 ** 3
QNAME = "MAR_JFM_Quarantine"


# ================================================================ helpers
def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024


def P(base, *rest):
    return os.path.join(base, *rest) if base else None


def fmt_date(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else "ไม่ทราบ"


def norm_path(p):
    return os.path.normcase(os.path.normpath(os.path.abspath(p)))


def decode_out(data):
    if not data:
        return ""
    if b"\x00" in data[:40]:  # wsl.exe / บางคำสั่งพ่น UTF-16LE
        return data.decode("utf-16-le", errors="replace").replace("\x00", "").lstrip("\ufeff")
    return data.decode("utf-8", errors="replace")


def run(cmd, timeout=60):
    """รันคำสั่ง คืน (returncode, stdout) ไม่ throw ไม่เด้งหน้าต่าง console"""
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.returncode, decode_out(r.stdout)
    except (OSError, subprocess.SubprocessError):
        return -1, ""


_LOG = lambda m: None  # noqa: E731  (ตัวส่งข้อความเข้า job log)


def step(msg):
    _LOG(f"[..] {msg}")


def is_reparse_st(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def is_reparse(p):
    """junction / symlink (กันวนลูปแบบ C:\\Users\\All Users)"""
    try:
        return is_reparse_st(os.lstat(p))
    except OSError:
        return False


def safe_walk(top, onerror=None):
    for root, dirs, files in os.walk(top, onerror=lambda e: None):
        dirs[:] = [d for d in dirs if not is_reparse(J(root, d))]
        yield root, dirs, files


def path_size(p):
    try:
        st = os.lstat(p)
    except OSError:
        return 0
    if is_reparse_st(st):
        return 0
    if not stat.S_ISDIR(st.st_mode):
        return st.st_size
    total = 0
    for root, _, files in safe_walk(p):
        for f in files:
            try:
                s = os.lstat(J(root, f))
                if not is_reparse_st(s):
                    total += s.st_size
            except OSError:
                pass
    return total


def is_old(p, days):
    if days <= 0:
        return True
    try:
        return time.time() - os.path.getmtime(p) > days * DAY
    except OSError:
        return False


def table(headers, rows):
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    for r in rows:
        out.append("| " + " | ".join(str(c).replace("|", "\\|").replace("\n", " ") for c in r) + " |")
    return out


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def drive_root():
    d = os.environ.get("SystemDrive")
    return (d + "\\") if d else os.path.abspath(os.sep)


def get_desktop():
    if winreg:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
                v, _ = winreg.QueryValueEx(k, "Desktop")
                p = os.path.expandvars(v)
                if os.path.isdir(p):
                    return p
        except OSError:
            pass
    p = J(os.path.expanduser("~"), "Desktop")
    return p if os.path.isdir(p) else os.path.expanduser("~")


def drive_of(p):
    return os.path.splitdrive(os.path.abspath(p))[0].upper()


# ---- ตรวจว่าไฟล์ถูกล็อก (เปิดค้าง) หรือไม่มีสิทธิ์ลบ ก่อนนับขนาด
if IS_WIN:
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                                 ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    _k32.CreateFileW.restype = ctypes.c_void_p
    _k32.CloseHandle.argtypes = [ctypes.c_void_p]
    _INVALID = ctypes.c_void_p(-1).value


def deletable(fp):
    if not IS_WIN:
        return os.access(os.path.dirname(fp) or ".", os.W_OK)
    h = _k32.CreateFileW(fp, 0x10000, 7, None, 3, 0x02200000, None)  # DELETE, share all, OPEN_EXISTING
    if h is None or h == _INVALID or h == 0:
        return False
    _k32.CloseHandle(h)
    return True


def fs_type(path):
    if not IS_WIN:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(64)
        root = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
        ok = ctypes.windll.kernel32.GetVolumeInformationW(root, None, 0, None, None, None, buf, 64)
        return buf.value if ok else ""
    except Exception:
        return ""


def tree_info(p, check_lock=False):
    """(ขนาดที่ลบได้, mtime ใหม่สุด, จำนวนไฟล์, จำนวนที่ข้ามเพราะล็อก)"""
    try:
        st = os.lstat(p)
    except OSError:
        return 0, 0.0, 0, 0
    if is_reparse_st(st):
        return 0, 0.0, 0, 0
    if not stat.S_ISDIR(st.st_mode):
        if check_lock and not deletable(p):
            return 0, st.st_mtime, 1, 1
        return st.st_size, st.st_mtime, 1, 0
    size, newest, n, skipped = 0, 0.0, 0, 0
    for root, _, files in safe_walk(p):
        for f in files:
            fp = J(root, f)
            try:
                s = os.lstat(fp)
            except OSError:
                continue
            if is_reparse_st(s):
                continue
            if check_lock and not deletable(fp):
                skipped += 1
                continue
            size += s.st_size
            n += 1
            newest = max(newest, s.st_mtime)
    return size, newest, n, skipped


# ---- processes
_PROC = {"t": 0, "names": set()}


def proc_snapshot():
    if time.time() - _PROC["t"] > 5:
        rc, out = run(["tasklist", "/fo", "csv", "/nh"], 30)
        names = set()
        for line in out.splitlines():
            m = re.match(r'"([^"]+)"', line)
            if m:
                names.add(m.group(1).lower())
        _PROC.update(t=time.time(), names=names)
    return _PROC["names"]


_FOREIGN = {}


def foreign_browser(exe):
    """มีเบราว์เซอร์ตัวนี้เปิดอยู่ที่ 'ไม่ใช่หน้าต่างของ MAR JFM' หรือไม่"""
    exe = exe.lower()
    if exe not in proc_snapshot():
        return False
    if exe in _FOREIGN and time.time() - _FOREIGN[exe][0] < 5:
        return _FOREIGN[exe][1]
    rc, out = run(["powershell", "-NoProfile", "-Command",
                   f"Get-CimInstance Win32_Process -Filter \"Name='{exe}'\" | ForEach-Object {{ $_.CommandLine }}"], 25)
    if rc != 0:
        res = True
    else:
        res = any(line.strip() and "--type=" not in line and "MAR_JFM" not in line for line in out.splitlines())
    _FOREIGN[exe] = (time.time(), res)
    return res


def busy_list(names):
    snap = proc_snapshot()
    out = []
    for n in names:
        if n.lower() in ("chrome.exe", "msedge.exe"):
            if foreign_browser(n):
                out.append(n)
        elif n.lower() in snap:
            out.append(n)
    return out


# ================================================================ settings / history
DATA_DIR = J(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "MAR_JFM")
DEFAULT_SETTINGS = {"roots": [], "vm_roots": [], "qdrive": "", "skip_wsl": False, "big_files": False, "browser": "", "dup_roots": [], "skip_dups": False}


def load_settings():
    s = dict(DEFAULT_SETTINGS)
    try:
        with open(J(DATA_DIR, "settings.json"), encoding="utf-8") as f:
            s.update({k: v for k, v in json.load(f).items() if k in DEFAULT_SETTINGS})
    except (OSError, ValueError):
        pass
    return s


def save_settings(s):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(J(DATA_DIR, "settings.json"), "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)


SETTINGS = load_settings()


def history_add(entry):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        entry["time"] = datetime.now().isoformat(timespec="seconds")
        with open(J(DATA_DIR, "history.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ================================================================ protected paths
def is_protected(p):
    """กันพลาด: โฟลเดอร์ระบบ/โฟลเดอร์ส่วนตัว/ตื้นเกินไป ห้ามแตะ"""
    n = norm_path(p)
    parts = [x for x in n.split(os.sep) if x]
    if len(parts) < 3:
        return True
    sysroot = os.environ.get("SystemRoot")
    if sysroot:
        sr = norm_path(sysroot)
        if n == sr or n.startswith(sr + os.sep):
            ok = (sr + os.sep + "temp", sr + os.sep + "softwaredistribution" + os.sep + "download")
            if not any(n == o or n.startswith(o + os.sep) for o in ok):
                return True
    home = os.path.expanduser("~")
    for k in ("Documents", "Desktop", "Downloads", "Pictures", "Music", "Videos"):
        if n == norm_path(J(home, k)):
            return True
    if n in (norm_path(home), norm_path(J(home, "AppData")), norm_path(J(home, "AppData", "Local")),
             norm_path(J(home, "AppData", "Roaming"))):
        return True
    return False


# ================================================================ rules (ข้อมูลล้วน ๆ เพิ่มเองได้ที่ DATA_DIR/rules/*.json)
def _rule(rid, group, title, desc, risk, default, roots, age=0, closed=(), why=""):
    return {"id": rid, "group": group, "title": title, "desc": desc, "risk": risk, "default": default,
            "roots": list(roots), "age": age, "closed": list(closed), "why": why}


BUILTIN_RULES = [
    _rule("temp.user", "temp", "ขยะชั่วคราวของคุณ", "ไฟล์ temp ที่โปรแกรมทิ้งไว้ (รวมไฟล์ temp ของ Photoshop) เฉพาะที่เก่ากว่า 2 วัน",
          "safe", True, ["%TEMP%/*"], age=2, why="โฟลเดอร์ temp มีไว้ให้ลบได้ โปรแกรมสร้างใหม่เองเมื่อต้องใช้"),
    _rule("temp.win", "temp", "ขยะชั่วคราวของ Windows", "C:\\Windows\\Temp เฉพาะที่เก่ากว่า 2 วัน (ต้องเปิดแอปแบบ Admin)",
          "safe", True, ["%SYSTEMROOT%/Temp/*"], age=2, why="ที่เก็บไฟล์ชั่วคราวของระบบ"),
    _rule("temp.crash", "temp", "ไฟล์ crash dump", "ไฟล์บันทึกตอนโปรแกรมพัง ใช้ดีบักเท่านั้น", "safe", True,
          ["%LOCALAPPDATA%/CrashDumps/*"], why="เป็นไฟล์รายงานข้อผิดพลาด ไม่กระทบโปรแกรม"),
    _rule("temp.thumb", "temp", "แคชรูปย่อ (thumbnail)", "Windows จะสร้างใหม่เองตอนเปิดโฟลเดอร์รูป", "safe", True,
          ["%LOCALAPPDATA%/Microsoft/Windows/Explorer/thumbcache_*.db"], why="เป็นแคช สร้างใหม่ได้"),
    _rule("temp.d3d", "temp", "แคช shader ของ DirectX", "เกม/โปรแกรมกราฟิกจะคอมไพล์ใหม่เองครั้งหน้า (อาจโหลดช้าลงครั้งแรก)",
          "safe", True, ["%LOCALAPPDATA%/D3DSCache/*"], why="เป็นแคชที่ระบบสร้างใหม่ได้"),
    _rule("temp.wu", "temp", "ไฟล์ Windows Update ที่โหลดค้าง", "ไฟล์อัปเดตที่ดาวน์โหลดแล้ว (เก่ากว่า 7 วัน)", "safe", False,
          ["%SYSTEMROOT%/SoftwareDistribution/Download/*"], age=7, why="Windows โหลดใหม่เองถ้าต้องใช้"),
    _rule("temp.wer", "temp", "รายงานข้อผิดพลาดของ Windows", "ไฟล์ Windows Error Reporting เก่ากว่า 7 วัน", "safe", True,
          ["%PROGRAMDATA%/Microsoft/Windows/WER/ReportArchive/*", "%PROGRAMDATA%/Microsoft/Windows/WER/ReportQueue/*"],
          age=7, why="เป็นรายงานที่ส่งแล้ว/รอส่ง ไม่กระทบระบบ"),
    _rule("app.adobe", "app", "แคชมีเดียของ Adobe", "Premiere/After Effects/Media Encoder แคชไฟล์เสียงและวิดีโอไว้ (ปิดโปรแกรม Adobe ก่อน)",
          "safe", True, ["%APPDATA%/Adobe/Common/Media Cache Files/*", "%APPDATA%/Adobe/Common/Media Cache/*"],
          closed=["Photoshop.exe", "Adobe Premiere Pro.exe", "AfterFX.exe", "Adobe Media Encoder.exe"],
          why="Adobe สร้างแคชใหม่เองตอนเปิดโปรเจกต์"),
    _rule("app.chrome", "app", "แคชของ Chrome", "แคชเว็บ ไม่แตะ bookmark/รหัสผ่าน/ประวัติ (ปิด Chrome ก่อน)", "safe", True,
          ["%LOCALAPPDATA%/Google/Chrome/User Data/*/Cache", "%LOCALAPPDATA%/Google/Chrome/User Data/*/Code Cache",
           "%LOCALAPPDATA%/Google/Chrome/User Data/*/GPUCache"], closed=["chrome.exe"],
          why="เบราว์เซอร์โหลดแคชใหม่เองเมื่อเปิดเว็บ"),
    _rule("app.edge", "app", "แคชของ Edge", "แคชเว็บ ไม่แตะ bookmark/รหัสผ่าน/ประวัติ (ปิด Edge ก่อน)", "safe", True,
          ["%LOCALAPPDATA%/Microsoft/Edge/User Data/*/Cache", "%LOCALAPPDATA%/Microsoft/Edge/User Data/*/Code Cache",
           "%LOCALAPPDATA%/Microsoft/Edge/User Data/*/GPUCache"], closed=["msedge.exe"],
          why="เบราว์เซอร์โหลดแคชใหม่เองเมื่อเปิดเว็บ"),
    _rule("app.firefox", "app", "แคชของ Firefox", "แคชเว็บของ Firefox (ปิด Firefox ก่อน)", "safe", True,
          ["%LOCALAPPDATA%/Mozilla/Firefox/Profiles/*/cache2"], closed=["firefox.exe"],
          why="Firefox โหลดแคชใหม่เองเมื่อเปิดเว็บ"),
    _rule("app.discord", "app", "แคชของ Discord", "รูป/ไฟล์ที่ Discord แคชไว้ (ปิด Discord ก่อน)", "safe", True,
          ["%APPDATA%/discord/Cache", "%APPDATA%/discord/Code Cache", "%APPDATA%/discord/GPUCache"],
          closed=["Discord.exe"], why="Discord โหลดใหม่เองเมื่อเปิดแชต"),
    _rule("app.vscode", "app", "แคชของ VS Code", "แคชและ log ของ VS Code (ไม่แตะ settings/extension/workspace) (ปิด VS Code ก่อน)", "safe", True,
          ["%APPDATA%/Code/Cache", "%APPDATA%/Code/CachedData", "%APPDATA%/Code/CachedExtensionVSIXs",
           "%APPDATA%/Code/logs"], closed=["Code.exe"], why="VS Code สร้างแคชใหม่เองตอนเปิด"),
]


def all_rules():
    rules = list(BUILTIN_RULES)
    for fp in glob.glob(J(DATA_DIR, "rules", "*.json")):  # กฎที่คุณ/เพื่อนเขียนเอง
        try:
            with open(fp, encoding="utf-8") as f:
                data = json.load(f)
            for r in (data if isinstance(data, list) else [data]):
                if all(k in r for k in ("id", "title", "roots")):
                    r.setdefault("group", "custom")
                    r.setdefault("desc", "")
                    r.setdefault("risk", "review")
                    r.setdefault("default", False)
                    r.setdefault("age", 0)
                    r.setdefault("closed", [])
                    r.setdefault("why", "กฎที่เพิ่มเอง")
                    r["id"] = "custom." + str(r["id"])
                    rules.append(r)
        except (OSError, ValueError):
            pass
    return rules


def expand(t):
    env = {k.upper(): v for k, v in os.environ.items()}
    env.setdefault("HOME", os.path.expanduser("~"))
    out = re.sub(r"%(\w+)%", lambda m: env.get(m.group(1).upper(), m.group(0)), t)
    return None if "%" in out else os.path.normpath(out)


def fid_of(prefix, key):
    return prefix + ":" + hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:10]


def scan_rule(r):
    """อ่านอย่างเดียว: คืน finding หรือ None ถ้าไม่มีอะไรในเครื่อง"""
    items, size, skipped = [], 0, 0
    for t in r["roots"]:
        pat = expand(t)
        if not pat:
            continue
        for p in glob.glob(pat):
            if is_protected(p) or is_reparse(p) or not is_old(p, r.get("age", 0)):
                continue
            sz, newest, n, sk = tree_info(p, check_lock=True)
            skipped += sk
            if n > 0 or sz > 0:
                items.append({"p": p, "fp": [sz, int(newest), n]})
                size += sz
    if not items or size <= 0:
        return None
    note = ""
    if skipped:
        note = f"ข้าม {skipped} ไฟล์ที่ถูกใช้งานอยู่/ไม่มีสิทธิ์ลบ" + ("" if is_admin() else " (ลองเปิดแอปแบบ Admin)")
    return {"id": "rule:" + r["id"], "kind": "rule", "group": r["group"], "title": r["title"], "desc": r["desc"],
            "risk": r["risk"], "default": bool(r["default"]), "size": size, "count": len(items),
            "paths": [i["p"] for i in items[:6]], "items": items, "busy": busy_list(r["closed"]),
            "closed": r["closed"], "why": r.get("why", ""), "note": note, "actions": ["delete"], "state": ""}


# ================================================================ quarantine
def q_base_for(path):
    drive = (SETTINGS.get("qdrive") or drive_of(path) or "").upper()
    desk = get_desktop()
    if drive == drive_of(desk) and "onedrive" not in desk.lower():
        base = J(desk, QNAME)
    else:
        base = (drive + os.sep if drive else os.path.abspath(os.sep)) + QNAME
    os.makedirs(base, exist_ok=True)
    if not norm_path(base).startswith(norm_path(desk)):
        _desktop_shortcut(base)
    return base


def _desktop_shortcut(target):
    try:
        lnk = J(get_desktop(), f"{QNAME} ({drive_of(target) or 'disk'}).lnk")
        if not os.path.exists(lnk) and IS_WIN:
            ps = (f'$s=(New-Object -ComObject WScript.Shell).CreateShortcut("{lnk}");'
                  f'$s.TargetPath="{target}";$s.Save()')
            run(["powershell", "-NoProfile", "-Command", ps], 20)
    except Exception:
        pass


def _mf_path(bd):
    return J(bd, "manifest.json")


def load_manifest(bd):
    try:
        with open(_mf_path(bd), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"version": 1, "created": datetime.now().isoformat(timespec="seconds"), "items": []}


def save_manifest(bd, m):
    tmp = _mf_path(bd) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=1)
    os.replace(tmp, _mf_path(bd))


def merge_move(src, dst):
    """ย้าย src -> dst (ถ้า dst มีอยู่แล้วให้รวมโฟลเดอร์) ใช้กับกู้คืน"""
    if not os.path.exists(dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
        return
    if os.path.isdir(src) and os.path.isdir(dst):
        for name in os.listdir(src):
            merge_move(J(src, name), J(dst, name))
        shutil.rmtree(src, ignore_errors=True)
    else:
        shutil.move(src, dst + ".restored")


def copy_verify_move(src, dst):
    """ข้ามไดรฟ์: ก๊อป -> ตรวจขนาดตรง -> ค่อยลบต้นฉบับ ทีละไฟล์"""
    if os.path.isfile(src):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        if os.path.getsize(dst) != os.path.getsize(src):
            os.remove(dst)
            raise OSError("ขนาดไฟล์ปลายทางไม่ตรง")
        os.remove(src)
        return
    for root, dirs, files in safe_walk(src):
        rel = os.path.relpath(root, src)
        os.makedirs(J(dst, rel), exist_ok=True)
        for f in files:
            copy_verify_move(J(root, f), J(dst, rel, f))
    shutil.rmtree(src, ignore_errors=True)


def q_move(path, reason, stamp):
    """ย้ายเข้า quarantine คืน (ok, ข้อความ, ขนาด)"""
    if is_protected(path):
        return False, "เป็นโฟลเดอร์ที่ป้องกันไว้", 0
    size = path_size(path)
    try:
        base = q_base_for(path)
    except OSError as e:
        return False, f"สร้างโฟลเดอร์ quarantine ไม่ได้: {e}", 0
    bd = J(base, stamp)
    cross = drive_of(path) != drive_of(base)
    if cross:
        free = shutil.disk_usage(base).free
        if free < size + max(GB, int(size * 0.05)):
            return False, f"ที่ว่างปลายทางไม่พอ (ต้องการ {human(size)} + ส่วนกันไว้ มี {human(free)})", 0
        if fs_type(base).upper() == "FAT32":
            for root, _, files in safe_walk(path) if os.path.isdir(path) else [(os.path.dirname(path), [], [os.path.basename(path)])]:
                for f in files:
                    try:
                        if os.path.getsize(J(root, f)) >= 4 * GB - 1:
                            return False, "ปลายทางเป็น FAT32 ใส่ไฟล์เกิน 4GB ไม่ได้", 0
                    except OSError:
                        pass
    try:
        os.makedirs(bd, exist_ok=True)
        m = load_manifest(bd)
        leaf = os.path.basename(path.rstrip("/\\")) or "item"
        stored = J(bd, f"{len(m['items']) + 1:03d}_{leaf}")
        entry = {"orig": path, "stored": stored, "size": size, "reason": reason, "state": "moving",
                 "cross": cross, "time": datetime.now().isoformat(timespec="seconds")}
        m["items"].append(entry)
        save_manifest(bd, m)  # เขียนบันทึกก่อนย้ายเสมอ ถ้าเขียนไม่ได้จะไม่ย้าย
    except OSError as e:
        return False, f"เขียนบันทึกไม่ได้ ({e}) ลองกด 'ล้างได้เลย' เพื่อเคลียร์ที่ก่อน", 0
    try:
        if cross:
            copy_verify_move(path, stored)
        else:
            os.replace(path, stored)
        entry["state"] = "done"
        save_manifest(bd, m)
        return True, "", size
    except OSError as e:
        entry["state"] = "failed:" + str(e)[:80]
        try:
            save_manifest(bd, m)
        except OSError:
            pass
        return False, f"ย้ายไม่สำเร็จ: {e}", 0


def q_bases():
    bases = []
    d = J(get_desktop(), QNAME)
    if os.path.isdir(d):
        bases.append(d)
    if IS_WIN:
        import string
        for c in string.ascii_uppercase:
            b = f"{c}:\\{QNAME}"
            if os.path.isdir(b) and b not in bases:
                bases.append(b)
    return bases


def q_list():
    out = []
    for base in q_bases():
        for name in sorted(os.listdir(base), reverse=True):
            bd = J(base, name)
            if os.path.isdir(bd) and os.path.exists(_mf_path(bd)):
                m = load_manifest(bd)
                items = [i for i in m["items"] if i["state"] in ("done", "moving") or i["state"].startswith("failed")]
                live = [i for i in items if os.path.exists(i["stored"])]
                out.append({"bd": bd, "name": name, "base": base, "created": m.get("created", ""),
                            "items": [{"orig": i["orig"], "size": i["size"], "reason": i["reason"],
                                       "idx": n, "present": os.path.exists(i["stored"])}
                                      for n, i in enumerate(m["items"]) if i["state"] != "restored"],
                            "size": sum(i["size"] for i in live), "count": len(live)})
    return out


def _valid_bd(bd):
    return any(norm_path(bd).startswith(norm_path(b) + os.sep) for b in q_bases())


def q_restore(bd, idx=None):
    if not _valid_bd(bd):
        return {"ok": False, "msg": "ไม่ใช่โฟลเดอร์ quarantine"}
    m = load_manifest(bd)
    done, errs = 0, []
    for n, it in enumerate(m["items"]):
        if idx is not None and n != idx:
            continue
        if it["state"] == "restored" or not os.path.exists(it["stored"]):
            continue
        try:
            merge_move(it["stored"], it["orig"])
            it["state"] = "restored"
            done += 1
        except OSError as e:
            errs.append(f"{it['orig']}: {e}")
    save_manifest(bd, m)
    if all(i["state"] == "restored" for i in m["items"]):
        shutil.rmtree(bd, ignore_errors=True)
    history_add({"action": "restore", "count": done})
    return {"ok": not errs, "restored": done, "errors": errs}


def q_purge(bd):
    if not _valid_bd(bd):
        return {"ok": False, "msg": "ไม่ใช่โฟลเดอร์ quarantine"}
    size = path_size(bd)
    shutil.rmtree(bd, ignore_errors=True)
    history_add({"action": "purge", "freed": size})
    return {"ok": not os.path.exists(bd), "freed": size}


# ================================================================ ลบ/ย้ายตาม finding
def remove_path(p):
    if is_protected(p):
        return 0
    before = path_size(p)
    try:
        if os.path.islink(p) or os.path.isfile(p):
            os.unlink(p)
        else:
            shutil.rmtree(p, ignore_errors=True)
    except OSError:
        pass
    return max(before - (path_size(p) if os.path.exists(p) else 0), 0)


def execute_finding(f, mode, stamp):
    """ทำกับ finding เดียว mode = 'delete' | 'quarantine' คืนสรุป"""
    res = {"id": f["id"], "freed": 0, "moved": 0, "skipped": [], "errors": []}
    if mode not in f.get("actions", []):
        res["errors"].append("รายการนี้ทำแบบนี้ไม่ได้")
        return res
    if f["kind"] == "rule" and busy_list(f.get("closed", [])):
        res["errors"].append("ต้องปิดโปรแกรมที่เกี่ยวข้องก่อน")
        return res
    for it in f["items"]:
        p = it["p"]
        if not os.path.exists(p):
            continue
        if is_protected(p):
            res["skipped"].append(f"{p} (ป้องกันไว้)")
            continue
        if f["kind"] == "dup" and not (os.path.isfile(it["keeper"]) and files_identical(it["keeper"], p)):
            res["skipped"].append(f"{p} (ตัวต้นฉบับหาย/เนื้อหาไม่เหมือนแล้ว ข้ามเพื่อความปลอดภัย)")
            continue
        sz, newest, n, _ = tree_info(p, check_lock=(f["kind"] == "rule"))
        if f["kind"] == "rule":
            same = [sz, int(newest), n] == it["fp"]
        else:  # เศษแอป/VM: ขนาดต้องไม่ต่างจากตอนสแกน
            same = abs(sz - it["fp"][0]) <= max(1024, it["fp"][0] // 1000)
        if not same:
            res["skipped"].append(f"{p} (เปลี่ยนไปจากตอนสแกน ข้ามเพื่อความปลอดภัย)")
            continue
        if mode == "quarantine":
            ok, msg, size = q_move(p, f["title"], stamp)
            if ok:
                res["moved"] += size
            else:
                res["errors"].append(f"{p}: {msg}")
        else:
            freed = remove_path(p)
            res["freed"] += freed
            if os.path.exists(p) and freed == 0:
                res["skipped"].append(f"{p} (ลบไม่ได้ อาจถูกใช้งานอยู่)")
    return res


# ================================================================ ตัวสแกนรายงาน (markdown)
def collect_recycle_bin():
    """รายงานเท่านั้น ไม่ลบ"""
    rb = J(drive_root(), "$Recycle.Bin")
    size = path_size(rb) if os.path.exists(rb) else 0
    L = ["## 2. Recycle Bin (สคริปต์ไม่แตะ)", ""]
    L.append(f"- ขนาดโดยประมาณ: **{human(size)}**" + ("" if is_admin() else " (ไม่ได้รันแบบ Admin ตัวเลขอาจต่ำกว่าจริง)"))
    L.append("- เปิด Recycle Bin ดูเองก่อน แล้วค่อยเลือกลบ/Restore ตามต้องการ")
    L.append("")
    return L, size


def dev_cache_defs():
    h = os.path.expanduser("~")
    local, roam = os.environ.get("LOCALAPPDATA", ""), os.environ.get("APPDATA", "")
    SAFE = "safe"
    CARE = "care"
    return [
        ("pip cache", [P(local, "pip", "Cache"), P(local, "pip", "cache")], "`pip cache purge`", SAFE),
        ("npm cache", [P(local, "npm-cache")], "`npm cache clean --force`", SAFE),
        ("Yarn cache", [P(local, "Yarn", "Cache")], "`yarn cache clean`", SAFE),
        ("pnpm store", [P(local, "pnpm", "store"), P(local, "pnpm-store")], "`pnpm store prune`", SAFE),
        ("Cargo registry/git cache", [J(h, ".cargo", "registry"), J(h, ".cargo", "git")],
         "ลบโฟลเดอร์ทิ้งได้ (หรือ `cargo install cargo-cache` แล้ว `cargo cache -a`)", SAFE),
        ("Rust toolchains", [J(h, ".rustup", "toolchains")],
         "`rustup toolchain list` แล้ว `rustup toolchain uninstall <ชื่อ>`", CARE),
        ("Gradle caches", [J(h, ".gradle", "caches"), J(h, ".gradle", "wrapper")],
         "ลบโฟลเดอร์ได้ (build ครั้งหน้าโหลดใหม่)", SAFE),
        ("Maven repository", [J(h, ".m2", "repository")], "ลบโฟลเดอร์ได้ (โหลดใหม่ตอน build)", SAFE),
        ("NuGet packages", [J(h, ".nuget", "packages"), P(local, "NuGet", "v3-cache")],
         "dotnet nuget locals all --clear", SAFE),
        ("Go build cache", [P(local, "go-build")], "`go clean -cache`", SAFE),
        ("Go module cache", [J(h, "go", "pkg", "mod")], "`go clean -modcache`", SAFE),
        ("Conda packages cache", [J(h, n, "pkgs") for n in ("miniconda3", "anaconda3", "miniforge3", "mambaforge")],
         "conda clean --all", SAFE),
        ("HuggingFace models/datasets", [J(h, ".cache", "huggingface")],
         "`huggingface-cli delete-cache` (เลือกลบทีละโมเดล)", CARE),
        ("PyTorch hub cache", [J(h, ".cache", "torch")], "ลบโฟลเดอร์ได้ ถ้าไม่ใช้โมเดลที่โหลดไว้แล้ว", CARE),
        ("VS Code cache", [P(roam, "Code", "Cache"), P(roam, "Code", "CachedData"),
                           P(roam, "Code", "CachedExtensionVSIXs"), P(roam, "Code", "logs")],
         "ปิด VS Code แล้วลบโฟลเดอร์เหล่านี้", SAFE),
        ("JetBrains caches/logs", [P(local, "JetBrains")],
         "ใน IDE: File > Invalidate Caches หรือลบโฟลเดอร์ของ IDE เวอร์ชันเก่า", CARE),
        ("Android emulator (AVD)", [J(h, ".android", "avd")], "ลบผ่าน Android Studio > Device Manager", CARE),
    ]


def collect_dev_caches():
    step("สแกน dev cache...")
    found = []
    for name, paths, cmd, risk in dev_cache_defs():
        existing = [p for p in paths if p and os.path.exists(p)]
        size = sum(path_size(p) for p in existing)
        if size > 5 * 1024**2:
            found.append((size, name, existing, cmd, risk))
    found.sort(reverse=True)

    safe_total = sum(f[0] for f in found if f[4] == "safe")
    L = ["## 3. Dev cache / ของที่เครื่องมือ dev เก็บไว้", "",
         "✅ = ลบแล้วโหลดใหม่ได้เอง | ⚠️ = อาจมีข้อมูลที่คุณโหลดมาเอง ดูก่อนลบ", ""]
    if not found:
        L += ["ไม่พบ cache ขนาดใหญ่", ""]
    for size, name, existing, cmd, risk in found:
        icon = "✅" if risk == "safe" else "⚠️"
        L.append(f"- [ ] {icon} **{name}** — {human(size)}")
        for p in existing:
            L.append(f"  - ที่อยู่: `{p}`")
        L.append(f"  - วิธีล้าง: {cmd}")
    L.append("")
    return L, safe_total


def collect_vhdx_docker(skip_wsl):
    """ไฟล์ดิสก์เสมือนของ WSL/Docker ที่มักใหญ่มาก และไม่หดเองแม้ลบไฟล์ข้างใน"""
    step("หาไฟล์ .vhdx ของ WSL/Docker...")
    local = os.environ.get("LOCALAPPDATA", "")
    pats = [
        P(local, "Packages", "*", "LocalState", "ext4.vhdx"),
        P(local, "Docker", "wsl", "**", "*.vhdx"),
        P(local, "wsl", "**", "*.vhdx"),
    ]
    files = []
    for pat in filter(None, pats):
        for p in glob.glob(pat, recursive=True):
            try:
                files.append((os.path.getsize(p), p))
            except OSError:
                pass
    files.sort(reverse=True)

    L = ["## 4. WSL / Docker (ไฟล์ดิสก์เสมือน)", ""]
    if not files:
        L += ["ไม่พบไฟล์ .vhdx", ""]
    else:
        L += ["ไฟล์เหล่านี้ **ห้ามลบตรง ๆ** (จะหายทั้ง distro/ข้อมูล Docker) และต่อให้ลบไฟล์ข้างในแล้ว ขนาดก็ไม่หดเอง ต้อง compact:", ""]
        L += table(["ขนาด", "ไฟล์"], [(human(s), f"`{p}`") for s, p in files])
        L += ["", "วิธี compact (หลังลบของข้างในแล้ว):", "```",
              "wsl --shutdown", "diskpart", 'select vdisk file="<path ของ .vhdx>"',
              "attach vdisk readonly", "compact vdisk", "detach vdisk", "exit", "```", ""]
    if shutil.which("docker") and not skip_wsl:
        rc, out = run(["docker", "system", "df"], timeout=20)
        if rc == 0 and out.strip():
            L += ["ดูว่า Docker กินอะไรอยู่ (`docker system df`):", "```", out.strip(), "```",
                  "ล้างของที่ไม่ได้ใช้: `docker system prune` (เพิ่ม `-a` จะลบ image ที่ไม่มี container ใช้ด้วย — ตรวจก่อน)", ""]
    return L, sum(s for s, _ in files)


def collect_system_files():
    step("เช็คไฟล์ระบบขนาดใหญ่...")
    root = drive_root()
    rows = []
    for name, note in [
        ("hiberfil.sys", "ไฟล์ Hibernate/Fast Startup ปิดได้ด้วย `powercfg -h off` (Admin) แต่จะใช้ Hibernate/Fast Startup ไม่ได้"),
        ("pagefile.sys", "Virtual memory ไม่ควรลบ/ปิด ถ้าอยากย้ายไปไดรฟ์อื่นทำที่ System Properties > Performance"),
        ("swapfile.sys", "ไฟล์ swap ของแอป Store ปล่อยไว้"),
    ]:
        p = J(root, name)
        try:
            rows.append((name, human(os.path.getsize(p)), note))
        except OSError:
            pass
    wo = J(root, "Windows.old")
    if os.path.isdir(wo):
        rows.append(("Windows.old", human(path_size(wo)),
                     "เหลือจากอัปเกรด Windows ลบผ่าน Settings > System > Storage > Temporary files (อย่าลบมือ)"))
    L = ["## 5. ไฟล์ระบบขนาดใหญ่", ""]
    L += table(["ไฟล์", "ขนาด", "หมายเหตุ"], rows) if rows else ["ไม่พบไฟล์ที่น่าสนใจ"]
    L.append("")
    return L


JUNK_DIR_NAMES = {"node_modules", ".venv", "venv", "env", "target"}


SKIP_WALK = {"appdata", ".git", "$recycle.bin", "application data", "onedrivetemp", "node_modules"}


def junk_kind(parent, name):
    full = J(parent, name)
    if name == "node_modules":
        return "node_modules (`npm install` ใหม่ได้)"
    if name in (".venv", "venv", "env") and os.path.exists(J(full, "pyvenv.cfg")):
        return "Python virtualenv (สร้างใหม่จาก requirements ได้)"
    if name == "target" and (os.path.exists(J(parent, "Cargo.toml")) or os.path.exists(J(parent, "pom.xml"))):
        return "build output (`cargo build` / `mvn package` ใหม่ได้)"
    return None


def project_last_activity(parent):
    newest = 0.0
    try:
        with os.scandir(parent) as it:
            for e in it:
                if e.name in JUNK_DIR_NAMES:
                    continue
                try:
                    newest = max(newest, e.stat(follow_symlinks=False).st_mtime)
                except OSError:
                    pass
    except OSError:
        pass
    return newest


def collect_stale_projects(roots, stale_days, min_mb):
    step("หาโปรเจกต์เก่าที่ยังมี node_modules / venv / build ค้าง (อาจนานหน่อย)...")
    found, active = [], 0
    for root in roots:
        if not os.path.isdir(root):
            continue
        for cur, dirs, _ in safe_walk(root, onerror=lambda e: None):
            keep = []
            for d in dirs:
                if d.lower() in SKIP_WALK and d != "node_modules":
                    continue
                if d.startswith(".") and d != ".venv":
                    continue
                kind = junk_kind(cur, d)
                if kind:
                    full = J(cur, d)
                    size = path_size(full)
                    if size >= min_mb * 1024**2:
                        last = project_last_activity(cur)
                        if last and time.time() - last > stale_days * DAY:
                            found.append((size, full, last, kind))
                        else:
                            active += 1
                    continue  # ไม่ลงไปในโฟลเดอร์พวกนี้
                keep.append(d)
            dirs[:] = keep
    found.sort(reverse=True)
    total = sum(f[0] for f in found)

    L = [f"## 6. โปรเจกต์เก่า (ไม่ได้แตะเกิน {stale_days} วัน) ที่ยังมีของที่สร้างใหม่ได้ค้างอยู่", ""]
    L.append(f"ค้นใน: {', '.join('`' + r + '`' for r in roots)} | ขนาดขั้นต่ำ {min_mb} MB | ข้ามโปรเจกต์ที่ยังใช้งานอยู่ {active} รายการ")
    L.append("")
    if not found:
        L += ["ไม่พบ", ""]
    for size, full, last, kind in found[:60]:
        L.append(f"- [ ] **{human(size)}** `{full}`")
        L.append(f"  - ชนิด: {kind} | โปรเจกต์ถูกแตะล่าสุด: {fmt_date(last)}")
    if len(found) > 60:
        L.append(f"- ...และอีก {len(found) - 60} รายการ")
    L += ["", "ลบได้เฉพาะโฟลเดอร์ `node_modules` / `venv` / `target` ไม่ใช่ตัวโปรเจกต์ (source code ยังอยู่ครบ)", ""]
    return L, total


def read_uninstall_entries():
    entries = []
    if winreg is None:
        return entries
    roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, sub in roots:
        try:
            key = winreg.OpenKey(hive, sub)
        except OSError:
            continue
        with key:
            i = 0
            while True:
                try:
                    keyname = winreg.EnumKey(key, i)
                except OSError:
                    break
                i += 1
                e = {"key": keyname, "name": "", "publisher": "", "version": "", "date": "",
                     "location": "", "source": "", "size_kb": 0, "system": 0}
                try:
                    with winreg.OpenKey(key, keyname) as k:
                        def q(v, default=""):
                            try:
                                return winreg.QueryValueEx(k, v)[0]
                            except OSError:
                                return default
                        e["name"] = q("DisplayName")
                        e["publisher"] = q("Publisher")
                        e["version"] = q("DisplayVersion")
                        e["date"] = q("InstallDate")
                        e["location"] = q("InstallLocation")
                        e["source"] = q("InstallSource")
                        e["size_kb"] = q("EstimatedSize", 0) or 0
                        e["system"] = q("SystemComponent", 0) or 0
                except OSError:
                    pass
                entries.append(e)
    return entries


def norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def installed_strings(entries):
    s = set()
    for e in entries:
        for k in ("key", "name", "publisher", "location", "source"):
            if isinstance(e[k], str) and e[k]:
                s.add(norm(e[k]))
    s.discard("")
    return s


def looks_installed(folder_name, installed):
    nf = norm(folder_name)
    if len(nf) < 4:  # ชื่อสั้นเกินไป เดายาก -> ถือว่าไม่แตะ
        return True
    return any(nf in s or (len(s) >= 4 and s in nf) for s in installed)


PROTECTED = {
    "microsoft", "windows", "windowsapps", "packages", "package cache", "temp", "common files",
    "internet explorer", "modifiablewindowsapps", "reference assemblies", "dotnet", "application data",
    "comms", "connecteddevices", "publishers", "programs", "d3dscache", "crashdumps", "history",
    "windows defender", "windows mail", "windows nt", "windows photo viewer", "windows security",
    "desktop", "documents", "downloads", "pictures", "music", "videos", "ssh", "nvidia", "nvidia corporation",
    "intel", "amd", "adobe", "google", "mozilla", "usoprivate", "usoshared",
}


APP_SKIP = re.compile(
    r"redistributable|\bredist\b|webview2|hotfix|security update|update for|\bdriver\b|vulkan|bonjour|physx",
    re.I,
)


def newest_mtime_shallow(path, max_depth=2, max_files=3000):
    newest, count = 0.0, 0
    base = path.rstrip(os.sep).count(os.sep)
    for root, dirs, files in safe_walk(path, onerror=lambda e: None):
        if root.count(os.sep) - base >= max_depth:
            dirs[:] = []
        for f in files:
            count += 1
            if count > max_files:
                return newest
            try:
                newest = max(newest, os.lstat(J(root, f)).st_mtime)
            except OSError:
                pass
    return newest


def collect_unused_apps(entries, min_mb, unused_days):
    step("ประเมินโปรแกรมที่น่าจะไม่ได้ใช้แล้ว...")
    env = os.environ.get
    index = []
    for base in (env("LOCALAPPDATA", ""), env("APPDATA", "")):
        if base and os.path.isdir(base):
            try:
                for n in os.listdir(base):
                    fp = J(base, n)
                    if os.path.isdir(fp) and len(norm(n)) >= 4:
                        index.append((norm(n), fp))
            except OSError:
                pass
    cache = {}
    rows = []
    seen = set()
    for e in entries:
        name = e["name"]
        if not name or e["system"] or APP_SKIP.search(name) or norm(name) in seen:
            continue
        seen.add(norm(name))
        size = int(e["size_kb"]) * 1024
        if size == 0 and e["location"] and os.path.isdir(e["location"]):
            size = path_size(e["location"])
        if size < min_mb * 1024**2:
            continue
        an = norm(name)
        last = 0.0
        for nf, fp in index:
            if nf in an or (len(an) >= 4 and an in nf):
                if fp not in cache:
                    cache[fp] = newest_mtime_shallow(fp)
                last = max(last, cache[fp])
        if last and time.time() - last < unused_days * DAY:
            continue  # มีร่องรอยใช้งานเมื่อไม่นานนี้
        d = e["date"]
        inst = f"{d[:4]}-{d[4:6]}-{d[6:8]}" if re.fullmatch(r"\d{8}", d or "") else "ไม่ทราบ"
        rows.append((size, name, e["publisher"] or "-", human(size), inst, fmt_date(last)))
    rows.sort(reverse=True)

    L = ["## 8. โปรแกรมที่ติดตั้งอยู่ แต่ดูเหมือนไม่ได้ใช้นานแล้ว (ประมาณการ)", "",
         f"- กรองเฉพาะโปรแกรมขนาด ≥ {min_mb} MB และไม่พบร่องรอยใช้งานใน AppData ภายใน {unused_days} วัน",
         "- **เป็นแค่การเดา** บางโปรแกรมใช้งานโดยไม่ทิ้งร่องรอย (เช่น เครื่องมือ command line) ดูแล้วตัดสินใจเอง",
         "- ถอนได้ที่ Settings > Apps > Installed apps", ""]
    if not rows:
        L += ["ไม่พบ หรืออ่านข้อมูลไม่ได้", ""]
    else:
        L += table(["โปรแกรม", "ผู้พัฒนา", "ขนาด", "ติดตั้งเมื่อ", "ร่องรอยใช้งานล่าสุด"],
                   [r[1:] for r in rows[:60]])
        L.append("")
    return L, sum(r[0] for r in rows)


PIP_PROBE = r'''
import json, re, sys
from collections import defaultdict
from importlib import metadata
dists = {}
for d in metadata.distributions():
    n = (d.metadata["Name"] or "").lower().replace("_", "-")
    if n:
        dists[n] = d
req_by = defaultdict(set)
for n, d in dists.items():
    for r in (d.requires or []):
        if "extra ==" in r:
            continue
        m = re.match(r"[A-Za-z0-9_.-]+", r)
        if m:
            rn = m.group(0).lower().replace("_", "-")
            if rn in dists and rn != n:
                req_by[rn].add(n)
out = []
for n, d in dists.items():
    size = 0
    try:
        for f in (d.files or []):
            try:
                size += f.locate().stat().st_size
            except Exception:
                pass
    except Exception:
        pass
    out.append({"name": n, "version": d.version, "size": size, "top": len(req_by[n]) == 0})
print(json.dumps({"exe": sys.executable, "ver": sys.version.split()[0], "pkgs": out}))
'''


def find_pythons():
    exes = [sys.executable]
    rc, out = run(["py", "-0p"], timeout=20)
    for line in out.splitlines():
        m = re.search(r"([A-Za-z]:\\.*?python\w*\.exe)", line)
        if m:
            exes.append(m.group(1))
    rc, out = run(["conda", "env", "list"], timeout=30) if shutil.which("conda") else (1, "")
    for line in out.splitlines():
        m = re.search(r"([A-Za-z]:\\\S.*)$", line.strip())
        if m and os.path.exists(J(m.group(1), "python.exe")):
            exes.append(J(m.group(1), "python.exe"))
    uniq, seen = [], set()
    for x in exes:
        k = os.path.normcase(os.path.realpath(x))
        if k not in seen and os.path.exists(x):
            seen.add(k)
            uniq.append(x)
    return uniq[:8]


def collect_pip():
    step("อ่านรายการ pip packages ในแต่ละ Python...")
    L = ["### 9.1 pip (Python)", "",
         "ตารางแสดงเฉพาะ package ที่ **ไม่มีตัวอื่นต้องพึ่ง** = น่าจะเป็นตัวที่คุณ `pip install` เองโดยตรง "
         "(ตัวที่เหลือเป็น dependency ที่ถูกลากมา)", ""]
    for exe in find_pythons():
        rc, out = run([exe, "-c", PIP_PROBE], timeout=180)
        try:
            data = json.loads(out.strip().splitlines()[-1])
        except Exception:
            L += [f"- `{exe}`: อ่านไม่ได้", ""]
            continue
        pk = data["pkgs"]
        tops = sorted([p for p in pk if p["top"] and p["name"] not in ("pip", "setuptools", "wheel")],
                      key=lambda p: -p["size"])
        total = sum(p["size"] for p in pk)
        L.append(f"**`{data['exe']}`** (Python {data['ver']}) — ทั้งหมด {len(pk)} packages, {human(total)}")
        L.append("")
        L += table(["package", "version", "ขนาดรวม"], [(p["name"], p["version"], human(p["size"])) for p in tops[:60]])
        if len(tops) > 60:
            L.append(f"\n...และอีก {len(tops) - 60} ตัว")
        L += ["", "ถอนติดตั้ง: `python -m pip uninstall <ชื่อ>`", ""]
    return L


def collect_other_packages(skip_wsl):
    step("อ่านรายการ package manager อื่น ๆ...")
    L = []
    # npm global
    npm = shutil.which("npm")
    L += ["### 9.2 npm (global)", ""]
    if npm:
        rc, out = run([npm, "ls", "-g", "--depth=0", "--json"], timeout=60)
        rc2, root = run([npm, "root", "-g"], timeout=30)
        try:
            deps = json.loads(out).get("dependencies", {})
        except Exception:
            deps = {}
        rows = []
        for n, v in deps.items():
            size = path_size(J(root.strip(), n)) if root.strip() else 0
            rows.append((size, n, v.get("version", "?")))
        rows.sort(reverse=True)
        L += table(["package", "version", "ขนาด"], [(n, v, human(s)) for s, n, v in rows]) if rows else ["ไม่มี"]
        L += ["", "ถอน: `npm uninstall -g <ชื่อ>`", ""]
    else:
        L += ["ไม่พบ npm", ""]

    # pipx / cargo / choco / scoop
    for title, cmd, how in [
        ("pipx", ["pipx", "list", "--short"], "`pipx uninstall <ชื่อ>`"),
        ("cargo install", ["cargo", "install", "--list"], "`cargo uninstall <ชื่อ>`"),
        ("Chocolatey", ["choco", "list", "-l", "-r"], "`choco uninstall <ชื่อ>` (Admin)"),
        ("Scoop", ["scoop", "list"], "`scoop uninstall <ชื่อ>`"),
    ]:
        exe = shutil.which(cmd[0])
        if not exe:
            continue
        rc, out = run([exe] + cmd[1:], timeout=60)
        lines = [x.rstrip() for x in out.splitlines() if x.strip()]
        if title == "cargo install":
            lines = [x for x in lines if not x.startswith(" ")]
        if lines:
            L += [f"### 9.x {title}", "", "```"] + lines[:80] + ["```", f"ถอน: {how}", ""]

    # conda envs
    if shutil.which("conda"):
        rc, out = run(["conda", "env", "list"], timeout=40)
        rows = []
        for line in out.splitlines():
            m = re.search(r"^(\S+)\s+\*?\s*([A-Za-z]:\\.*)$", line.strip())
            if m and os.path.isdir(m.group(2)):
                rows.append((path_size(m.group(2)), m.group(1), m.group(2)))
        rows.sort(reverse=True)
        if rows:
            L += ["### 9.x Conda environments", ""]
            L += table(["env", "ขนาด", "ที่อยู่"], [(n, human(s), f"`{p}`") for s, n, p in rows])
            L += ["", "ลบ env ที่ไม่ใช้: `conda env remove -n <ชื่อ>`", ""]

    if not skip_wsl:
        L += collect_wsl()
    return L


def collect_wsl():
    step("อ่านรายการ apt ใน WSL (อาจต้องรอ distro เปิดขึ้นมา)...")
    L = ["### 9.x WSL (apt)", ""]
    if not shutil.which("wsl"):
        return L + ["ไม่พบ WSL", ""]
    rc, out = run(["wsl", "-l", "-q"], timeout=30)
    distros = [x.strip() for x in out.splitlines() if x.strip() and not x.strip().lower().startswith("docker-desktop")]
    if not distros:
        return L + ["ไม่พบ distro", ""]
    for d in distros:
        L += [f"#### {d}", ""]
        rc, hist = run(["wsl", "-d", d, "-e", "bash", "-c",
                        "zcat -f /var/log/apt/history.log* 2>/dev/null | grep -E '^(Start-Date|Commandline):'"],
                       timeout=90)
        cmds, date = [], ""
        for line in hist.splitlines():
            if line.startswith("Start-Date:"):
                date = line.split(":", 1)[1].strip()
            elif line.startswith("Commandline:") and re.search(r"\binstall\b", line):
                cmds.append((date, line.split(":", 1)[1].strip()))
        cmds.sort(reverse=True)
        if cmds:
            L += ["คำสั่ง `apt install` ที่เคยรัน (ล่าสุดก่อน):", ""]
            L += ["- " + f"`{c}` — {dt.split()[0] if dt else '?'}" for dt, c in cmds[:40]]
            L.append("")
        rc, big = run(["wsl", "-d", d, "-e", "bash", "-c",
                       "dpkg-query -W -f='${Installed-Size}\\t${Package}\\n' $(apt-mark showmanual) 2>/dev/null | sort -rn | head -30"],
                      timeout=90)
        rows = []
        for line in big.splitlines():
            parts = line.split("\t")
            if len(parts) == 2 and parts[0].isdigit():
                rows.append((human(int(parts[0]) * 1024), parts[1]))
        if rows:
            L += ["package ที่ถูกติดตั้งแบบ manual ขนาดใหญ่สุด 30 อันดับ:", ""]
            L += table(["ขนาด", "package"], rows)
            L.append("")
        if not cmds and not rows:
            L += ["อ่านข้อมูลไม่ได้ (distro อาจไม่ใช่ Debian/Ubuntu)", ""]
        L += ["ถอน: `sudo apt remove <ชื่อ>` แล้ว `sudo apt autoremove` | ล้างแคช: `sudo apt clean`", ""]
    return L


def collect_big_files():
    step("สแกนไฟล์ใหญ่สุดทั้งไดรฟ์ (ช้า รอสักครู่)...")
    heap = []
    for root, _, files in safe_walk(drive_root(), onerror=lambda e: None):
        for f in files:
            fp = J(root, f)
            try:
                if os.path.islink(fp):
                    continue
                item = (os.path.getsize(fp), fp)
            except OSError:
                continue
            if len(heap) < 25:
                heapq.heappush(heap, item)
            else:
                heapq.heappushpop(heap, item)
    heap.sort(reverse=True)
    L = ["## 10. ไฟล์ใหญ่สุด 25 อันดับในไดรฟ์", "",
         "ไฟล์ใน `Windows`, `Program Files` อย่าลบมือ ให้ถอนผ่านโปรแกรม/Settings", ""]
    L += table(["ขนาด", "ไฟล์"], [(human(s), f"`{p}`") for s, p in heap])
    L.append("")
    return L


# ================================================================ VMware (ฝั่ง host ไม่ต้องเปิด VM ไม่ต้องใช้รหัสผ่าน)
VMWARE_PROCS = ["vmware.exe", "vmplayer.exe", "vmware-vmx.exe"]
VM_EXTS = (".vmdk", ".vmem", ".vmss", ".vmsn", ".vmsd", ".nvram")
_RE_DELTA = re.compile(r"-\d{6}(-s\d+)?\.vmdk$", re.I)


def vmware_inventory():
    return P(os.environ.get("APPDATA"), "VMware", "inventory.vmls")


def read_text_keep(path):
    with open(path, "r", encoding="utf-8", errors="surrogateescape", newline="") as f:
        return f.read()


def parse_inventory(path):
    """คืน {index: {'config':..., 'name':...}}"""
    ents = {}
    try:
        txt = read_text_keep(path)
    except OSError:
        return ents
    for line in txt.splitlines():
        m = re.match(r'^vmlist(\d+)\.(\w+)\s*=\s*"(.*)"\s*$', line)
        if m:
            ents.setdefault(int(m.group(1)), {})[m.group(2).lower()] = m.group(3)
    return {i: e for i, e in ents.items() if "config" in e}


def vm_roots():
    roots = []
    prefs = P(os.environ.get("APPDATA"), "VMware", "preferences.ini")
    try:
        for line in read_text_keep(prefs).splitlines():
            m = re.match(r'^\s*prefvmx\.defaultVMPath\s*=\s*"(.*)"', line, re.I)
            if m:
                roots.append(m.group(1))
    except OSError:
        pass
    roots.append(J(os.path.expanduser("~"), "Documents", "Virtual Machines"))
    roots += list(SETTINGS.get("vm_roots", []))
    for e in parse_inventory(vmware_inventory() or "").values():
        d = os.path.dirname(os.path.dirname(e["config"]))
        if d:
            roots.append(d)
    out, seen = [], set()
    for r in roots:
        if r and os.path.isdir(r) and norm_path(r) not in seen:
            seen.add(norm_path(r))
            out.append(r)
    return out


def find_vmx(roots, depth=3):
    found, seen = [], set()
    for root in roots:
        base = root.rstrip(os.sep).count(os.sep)
        for cur, dirs, files in safe_walk(root):
            if cur.count(os.sep) - base >= depth:
                dirs[:] = []
            for f in files:
                if f.lower().endswith(".vmx") and norm_path(J(cur, f)) not in seen:
                    seen.add(norm_path(J(cur, f)))
                    found.append(J(cur, f))
    return found


def vm_breakdown(vmx):
    folder = os.path.dirname(vmx)
    b = {"name": os.path.splitext(os.path.basename(vmx))[0], "vmx": vmx, "folder": folder, "total": 0, "disk": 0,
         "snap": 0, "suspend": 0, "logs": 0, "other": 0, "mtime": 0.0, "locked": False, "snaps": 0}
    for root, dirs, files in safe_walk(folder):
        if any(d.lower().endswith(".lck") for d in dirs):
            b["locked"] = True
        for f in files:
            try:
                st = os.lstat(J(root, f))
            except OSError:
                continue
            n, low = st.st_size, f.lower()
            b["total"] += n
            b["mtime"] = max(b["mtime"], st.st_mtime)
            if low.endswith(".vmdk"):
                if _RE_DELTA.search(low):
                    b["snap"] += n
                    b["snaps"] += 1
                else:
                    b["disk"] += n
            elif low.endswith(".vmsn") or low.endswith(".vmsd"):
                b["snap"] += n
            elif low.endswith(".vmem") or low.endswith(".vmss"):
                b["suspend"] += n
            elif low.endswith(".log"):
                b["logs"] += n
            else:
                b["other"] += n
    return b


def _vmx_disks(vmx):
    """vmdk ที่ .vmx อ้างถึง"""
    out = []
    try:
        for line in read_text_keep(vmx).splitlines():
            m = re.match(r'^\s*[\w:.]+\.fileName\s*=\s*"(.*\.vmdk)"', line, re.I)
            if m:
                p = m.group(1)
                out.append(norm_path(p if os.path.isabs(p) else J(os.path.dirname(vmx), p)))
    except OSError:
        pass
    return out


def referenced_disks(vmx_list):
    """vmdk ทั้งหมดที่มี VM อ้างถึง รวมสาย parent ของ snapshot/linked clone"""
    ref, todo = set(), []
    for v in vmx_list:
        todo += _vmx_disks(v)
    while todo:
        d = todo.pop()
        if d in ref:
            continue
        ref.add(d)
        try:
            if os.path.getsize(d) < 65536:  # ไฟล์ descriptor ขนาดเล็ก (ข้อความ)
                txt = read_text_keep(d)
                for m in re.finditer(r'parentFileNameHint\s*=\s*"(.*?)"', txt):
                    p = m.group(1)
                    todo.append(norm_path(p if os.path.isabs(p) else J(os.path.dirname(d), p)))
        except OSError:
            pass
    return ref


def find_orphans(roots, vmx_list):
    """โฟลเดอร์ที่มีไฟล์ของ VM แต่ไม่มี .vmx และไม่มี VM ไหนอ้างถึง"""
    ref = referenced_disks(vmx_list)
    out = []
    for root in roots:
        try:
            level1 = [J(root, n) for n in os.listdir(root)]
        except OSError:
            continue
        cands = [d for d in level1 if os.path.isdir(d) and not is_reparse(d)]
        for d in list(cands):  # ลงไปอีกชั้นเดียว
            try:
                cands += [J(d, n) for n in os.listdir(d) if os.path.isdir(J(d, n)) and not is_reparse(J(d, n))]
            except OSError:
                pass
        for d in cands:
            try:
                names = os.listdir(d)
            except OSError:
                continue
            low = [n.lower() for n in names]
            has_vm_files = any(n.endswith(VM_EXTS) for n in low) or any(n.endswith(".lck") for n in low)
            if not has_vm_files or any(n.endswith(".vmx") for n in low):
                continue
            referenced = [n for n in names if n.lower().endswith(".vmdk") and norm_path(J(d, n)) in ref]
            if referenced:
                continue  # มี VM อื่นใช้อยู่ ไม่ใช่กำพร้า
            out.append(d)
    return out


def vmware_scan():
    """คืน (vms, ghosts, orphan_findings, roots)"""
    roots = vm_roots()
    inv = parse_inventory(vmware_inventory() or "")
    vmx_all = find_vmx(roots)
    for e in inv.values():
        if os.path.exists(e["config"]) and norm_path(e["config"]) not in {norm_path(v) for v in vmx_all}:
            vmx_all.append(e["config"])
    vms = sorted((vm_breakdown(v) for v in vmx_all), key=lambda b: -b["total"])

    ghosts = []
    for i, e in sorted(inv.items()):
        cfg = e["config"]
        if os.path.exists(cfg):
            continue
        drive = os.path.splitdrive(cfg)[0]
        if cfg.startswith("\\\\") or (drive and not os.path.exists(drive + os.sep)):
            state, why = "offline", "ไดรฟ์/เครือข่ายที่เก็บ VM นี้ไม่ได้ต่ออยู่ ไม่ใช่ผี (VM อาจยังอยู่) ไม่แตะ"
        elif not os.path.isdir(os.path.dirname(cfg)):
            state, why = "ghost", "โฟลเดอร์ของ VM ถูกลบไปแล้ว"
        else:
            state, why = "ghost", "โฟลเดอร์ยังอยู่ แต่ไม่มีไฟล์ .vmx แล้ว"
        ghosts.append({"idx": i, "name": e.get("displayname", os.path.basename(cfg)), "vmx": cfg, "state": state,
                       "why": why})

    orphans = []
    now = time.time()
    for d in find_orphans(roots, vmx_all):
        size, newest, n, _ = tree_info(d)
        if size <= 0:
            continue
        locked = any(x.lower().endswith(".lck") for x in os.listdir(d))
        old = newest and now - newest > 30 * DAY
        reasons = [[True, "ไม่มีไฟล์ .vmx ในโฟลเดอร์นี้"],
                   [True, "ไม่มี VM ไหนที่สแกนเจอ อ้างถึง disk ในโฟลเดอร์นี้ (รวมสาย snapshot/clone)"],
                   [bool(old), f"ไม่ถูกแก้ไขเกิน 30 วัน (ล่าสุด {fmt_date(newest)})"],
                   [not locked, "ไม่มีไฟล์ .lck (ไม่ได้ถูกใช้งานอยู่)"]]
        high = all(r[0] for r in reasons)
        orphans.append({"id": fid_of("orph", d), "kind": "orphan", "group": "vm", "title": os.path.basename(d),
                        "desc": "โฟลเดอร์กำพร้าของ VM: มี disk/RAM/snapshot แต่ตัวกำหนด VM (.vmx) หายไปแล้ว",
                        "risk": "review", "default": False, "size": size, "count": 1, "paths": [d],
                        "items": [{"p": d, "fp": [size, int(newest), n]}], "reasons": reasons,
                        "confidence": "high" if high else "low", "busy": [], "closed": [],
                        "why": f"สแกนเฉพาะ: {', '.join(roots)} ถ้ามี VM ที่อยู่ที่อื่นใช้ไฟล์เหล่านี้อยู่ ให้ใช้ quarantine ก่อน",
                        "note": "", "actions": ["quarantine", "delete"] if high else [], "state": ""})
    return vms, ghosts, orphans, roots


def remove_ghosts(idxs):
    inv_path = vmware_inventory()
    if not inv_path or not os.path.exists(inv_path):
        return {"ok": False, "msg": "ไม่พบไฟล์ inventory ของ VMware"}
    if busy_list(VMWARE_PROCS):
        return {"ok": False, "msg": "ต้องปิด VMware Workstation/Player ก่อน (ถ้าเปิดอยู่มันจะเขียนทับไฟล์นี้)"}
    before = parse_inventory(inv_path)
    ghost_idx = {g["idx"] for g in vmware_scan()[1] if g["state"] == "ghost"}
    idxs = [i for i in idxs if i in ghost_idx and i in before]
    if not idxs:
        return {"ok": False, "msg": "ไม่มีรายการผีที่ลบได้ (อาจถูกจัดการไปแล้ว)"}
    txt = read_text_keep(inv_path)
    bak = f"{inv_path}.bak-{datetime.now():%Y%m%d-%H%M%S}"
    shutil.copy2(inv_path, bak)
    kept = [ln for ln in txt.splitlines(keepends=True)
            if not any(re.match(rf"^vmlist{i}\.", ln) for i in idxs)]
    new_txt = "".join(kept)
    tmp = inv_path + ".tmp"
    with open(tmp, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
        f.write(new_txt)
    os.replace(tmp, inv_path)
    after = parse_inventory(inv_path)
    if len(after) != len(before) - len(idxs) or any(i in after for i in idxs):  # รูปแบบไม่ตรงที่คาด -> คืนไฟล์เดิม
        shutil.copy2(bak, inv_path)
        return {"ok": False, "msg": "ผลลัพธ์ไม่ตรงที่คาด จึงคืนไฟล์เดิมให้แล้ว (ให้คลิกขวา Remove ใน VMware แทน)"}
    history_add({"action": "vm_ghosts", "removed": len(idxs), "backup": bak})
    return {"ok": True, "removed": len(idxs), "backup": bak}


# ================================================================ เศษแอปที่ถอนแล้ว (ลบได้เฉพาะที่มั่นใจ)
PROTECTED |= {"npm", "pip", "npm-cache", "pnpm", "yarn", "nuget", "docker", "jetbrains", "code", "python",
              "pypoetry", "uv", "temp", "cache", "caches", "vmware", "ssh", "gnupg", "packages",
              "mar_jfm", QNAME.lower()}
BIN_EXT = (".exe", ".dll", ".sys", ".msi", ".ocx", ".scr")
PROJECT_FILES = {"package.json", "pyproject.toml", "cargo.toml", "go.mod", "pom.xml", "cmakelists.txt", "makefile",
                 "requirements.txt", "build.gradle"}


def reg_values(hive, sub):
    out = []
    if winreg is None:
        return out
    try:
        with winreg.OpenKey(hive, sub) as k:
            i = 0
            while True:
                try:
                    out.append(str(winreg.EnumValue(k, i)[1]))
                except OSError:
                    break
                i += 1
    except OSError:
        pass
    return out


def reference_blob():
    """ข้อความรวมของทุกที่ที่ 'ชี้ไปหา' โปรแกรม: Service, Task, Startup, Start Menu, PATH, App Paths"""
    parts = [os.environ.get("PATH", "")]
    if winreg:
        H, U = winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER
        for hive, sub in [(H, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Run"),
                          (H, r"SOFTWARE\Microsoft\Windows\CurrentVersion\RunOnce"),
                          (H, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Run"),
                          (U, r"Software\Microsoft\Windows\CurrentVersion\Run"),
                          (U, r"Software\Microsoft\Windows\CurrentVersion\RunOnce")]:
            parts += reg_values(hive, sub)
        for hive, base, vals in [(H, r"SYSTEM\CurrentControlSet\Services", ("ImagePath",)),
                                 (H, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths", ("", "Path"))]:
            try:
                with winreg.OpenKey(hive, base) as k:
                    i = 0
                    while True:
                        try:
                            name = winreg.EnumKey(k, i)
                        except OSError:
                            break
                        i += 1
                        try:
                            with winreg.OpenKey(k, name) as sk:
                                for v in vals:
                                    try:
                                        parts.append(str(winreg.QueryValueEx(sk, v)[0]))
                                    except OSError:
                                        pass
                        except OSError:
                            pass
            except OSError:
                pass
    tasks = J(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "Tasks")
    for root, _, files in safe_walk(tasks):
        for f in files:
            try:
                with open(J(root, f), "rb") as fh:
                    parts.append(decode_out(fh.read(200000)))
            except OSError:
                pass
    if IS_WIN:
        ps = ('$s=New-Object -ComObject WScript.Shell;Get-ChildItem "$env:ProgramData\\Microsoft\\Windows\\Start Menu",'
              '"$env:APPDATA\\Microsoft\\Windows\\Start Menu" -Recurse -Filter *.lnk -ErrorAction SilentlyContinue | '
              'ForEach-Object { $s.CreateShortcut($_.FullName).TargetPath }')
        parts.append(run(["powershell", "-NoProfile", "-Command", ps], 60)[1])
    return "\n".join(parts).lower().replace("/", "\\")


def leftover_probe(path, cap=300000):
    size, newest, n, has_bin, has_proj, top = 0, 0.0, 0, False, False, []
    for root, dirs, files in safe_walk(path):
        if ".git" in dirs:
            has_proj = True
        for f in files:
            n += 1
            if n > cap:
                return size, newest, n, True, has_proj, top  # ใหญ่เกินจะตรวจ ถือว่าไม่แน่ใจ
            try:
                st = os.lstat(J(root, f))
            except OSError:
                continue
            size += st.st_size
            newest = max(newest, st.st_mtime)
            low = f.lower()
            if low.endswith(BIN_EXT):
                has_bin = True
            if low in PROJECT_FILES or low.endswith((".sln", ".csproj")):
                has_proj = True
            item = (st.st_size, J(root, f))
            if len(top) < 3:
                heapq.heappush(top, item)
            else:
                heapq.heappushpop(top, item)
    return size, newest, n, has_bin, has_proj, sorted(top, reverse=True)


def leftover_findings(entries, min_mb=20, age_days=180):
    env = os.environ.get
    roots = [env("LOCALAPPDATA", ""), env("APPDATA", ""), env("PROGRAMDATA", ""), env("ProgramFiles", ""),
             env("ProgramFiles(x86)", "")]
    installed = installed_strings(entries)
    if not installed:
        return []
    blob = None
    out, now = [], time.time()
    for root in dict.fromkeys(r for r in roots if r and os.path.isdir(r)):
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for name in names:
            full = J(root, name)
            low = name.lower()
            if not os.path.isdir(full) or is_reparse(full) or low in PROTECTED or low.startswith(("microsoft", "windows")):
                continue
            if looks_installed(name, installed) or is_protected(full):
                continue
            size, newest, n, has_bin, has_proj, top = leftover_probe(full)
            if size < min_mb * 1024 ** 2:
                continue
            if blob is None:
                step("ตรวจว่ามี Service / Task / Startup ชี้ไปหาโฟลเดอร์ไหนบ้าง...")
                blob = reference_blob()
            ref = full.lower() in blob
            old = bool(newest) and now - newest > age_days * DAY
            reasons = [[True, "ชื่อไม่ตรงกับโปรแกรมที่ติดตั้งอยู่ใน registry"],
                       [not ref, "ไม่มี Service / Task / Startup / Start Menu / PATH ชี้มาที่โฟลเดอร์นี้"],
                       [not has_bin, "ไม่มีไฟล์ .exe/.dll ข้างใน (เหลือแต่ข้อมูล/แคช/log)"],
                       [old, f"ไม่มีไฟล์ถูกแก้ไขเกิน {age_days} วัน (ล่าสุด {fmt_date(newest)})"],
                       [not has_proj, "ไม่ใช่โฟลเดอร์โปรเจกต์ (ไม่มี .git / package.json ฯลฯ)"]]
            high = all(r[0] for r in reasons)
            out.append({"id": fid_of("left", full), "kind": "leftover", "group": "leftover", "title": name,
                        "desc": f"เศษที่น่าจะเหลือจากแอปที่ถอนไปแล้ว ({full})", "risk": "review", "default": False,
                        "size": size, "count": 1, "paths": [full], "items": [{"p": full, "fp": [size, int(newest), n]}],
                        "reasons": reasons, "confidence": "high" if high else "low", "busy": [], "closed": [],
                        "why": "ผ่านครบทุกข้อ จึงถือว่ามั่นใจ แต่ยังแนะนำให้ย้ายเข้า quarantine ก่อน" if high else
                               "ยังไม่ผ่านบางข้อ จึงไม่ปล่อยให้ลบ เปิดโฟลเดอร์ดูเองก่อน",
                        "note": ", ".join(f"{os.path.relpath(fp, full)} ({human(s)})" for s, fp in top),
                        "actions": ["quarantine", "delete"] if high else [], "state": ""})
    out.sort(key=lambda f: (f["confidence"] != "high", -f["size"]))
    return out


def registry_ghosts(entries):
    out = []
    for e in entries:
        loc = (e.get("location") or "").strip().strip('"')
        if e.get("name") and loc and not os.path.exists(loc):
            drive = os.path.splitdrive(loc)[0]
            if drive and os.path.exists(drive + os.sep):
                out.append((e["name"], loc))
    return out


# ================================================================ ไฟล์ซ้ำ (ชื่อลงท้าย (1) (2) / - Copy แล้ว "เทียบเนื้อหาจริง" ก่อนเสมอ)
DUP_SUFFIX = re.compile(r"^(?P<base>.+?)(?:\s*\(\d{1,3}\)|\s*-\s*(?:copy|สำเนา)(?:\s*\(\d{1,3}\))?|\s+copy(?:\s+\d{1,3})?)$", re.I)
DUP_PREFIX = re.compile(r"^(?:copy of|สำเนาของ)\s+(?P<base>.+)$", re.I)
DUP_SKIP_DIRS = {"appdata", "node_modules", ".git", "venv", ".venv", "__pycache__", "site-packages",
                 "virtual machines", "$recycle.bin", QNAME.lower()}


def files_identical(a, b, chunk=1 << 20):
    """เทียบทีละไบต์ (หยุดทันทีที่ต่าง) ไม่เชื่อแค่ชื่อหรือขนาด"""
    try:
        if os.path.getsize(a) != os.path.getsize(b):
            return False
        with open(a, "rb") as fa, open(b, "rb") as fb:
            while True:
                x, y = fa.read(chunk), fb.read(chunk)
                if x != y:
                    return False
                if not x:
                    return True
    except OSError:
        return False


def dup_default_roots():
    home = os.path.expanduser("~")
    roots = [J(home, n) for n in ("Downloads", "Documents", "Pictures", "Videos", "Music")] + [get_desktop()]
    return [r for r in dict.fromkeys(roots) if os.path.isdir(r)]


def dup_scan(roots):
    """คืน (findings ที่ซ้ำจริง, รายการที่ชื่อคล้ายสำเนาแต่ไม่ซ้ำจริง)"""
    cands = {}
    for root in roots:
        for cur, dirs, files in safe_walk(root):
            dirs[:] = [d for d in dirs if d.lower() not in DUP_SKIP_DIRS and not d.startswith(".")]
            names = {f.lower(): f for f in files}
            for f in files:
                stem, ext = os.path.splitext(f)
                m = DUP_SUFFIX.match(stem) or DUP_PREFIX.match(stem)
                base = m.group("base").rstrip() if m else ""
                if not base:
                    continue
                orig = names.get((base + ext).lower())
                ent = cands.setdefault((norm_path(cur), (base + ext).lower()),
                                       {"orig": J(cur, orig) if orig else None, "copies": []})
                ent["copies"].append(J(cur, f))

    found, notdup = [], []
    for ent in cands.values():
        members = ([ent["orig"]] if ent["orig"] else []) + ent["copies"]
        members = [p for p in members if os.path.isfile(p) and not is_reparse(p)]
        by_size = {}
        for p in members:
            try:
                by_size.setdefault(os.path.getsize(p), []).append(p)
            except OSError:
                pass
        clusters = []
        for sz, mem in by_size.items():
            if sz == 0:
                continue
            reps = []
            for p in mem:
                for g in reps:
                    if files_identical(g[0], p):
                        g.append(p)
                        break
                else:
                    reps.append([p])
            clusters += [g for g in reps if len(g) >= 2]
        in_cluster = {p for g in clusters for p in g}
        for p in ent["copies"]:
            if p in members and p not in in_cluster:
                why = ("ไม่มีไฟล์ต้นฉบับในโฟลเดอร์เดียวกัน และไม่ซ้ำกับไฟล์ไหนเลย (แค่ชื่อลงท้ายเหมือนสำเนา)"
                       if not ent["orig"] else
                       f"เนื้อหาต่างจาก '{os.path.basename(ent['orig'])}' (ขนาด/เนื้อหาไม่ตรง) น่าจะเป็นคนละไฟล์หรือเวอร์ชันที่แก้แล้ว")
                notdup.append((p, why))
        for g in clusters:
            def rank(p):
                is_orig = (p != ent["orig"])  # ตัวต้นฉบับ (ไม่มีส่วนต่อท้าย) ได้เป็นตัวที่เก็บไว้ก่อน
                try:
                    mt = os.path.getmtime(p)
                except OSError:
                    mt = 0
                return (is_orig, mt, len(os.path.basename(p)))
            g.sort(key=rank)
            keeper, copies = g[0], g[1:]
            items, size = [], 0
            for c in copies:
                try:
                    st = os.stat(c)
                except OSError:
                    continue
                items.append({"p": c, "fp": [st.st_size, int(st.st_mtime), 1], "keeper": keeper})
                size += st.st_size
            if not items:
                continue
            kb = os.path.basename(keeper)
            found.append({"id": fid_of("dup", keeper + "|" + "|".join(sorted(c["p"] for c in items))), "kind": "dup",
                          "group": "dup", "title": f"{kb}  ({len(items)} สำเนา)",
                          "desc": f"สำเนาที่เนื้อหาเหมือน '{kb}' ทุกไบต์ ในโฟลเดอร์ {os.path.dirname(keeper)}",
                          "risk": "review", "default": False, "size": size, "count": len(items),
                          "paths": [keeper] + [c["p"] for c in items[:5]], "items": items,
                          "reasons": [[True, f"ตัวที่จะเก็บไว้ยังอยู่: {keeper}"],
                                      [True, f"ขนาดเท่ากัน {human(os.path.getsize(keeper))}"],
                                      [True, "เนื้อหาตรงกันทุกไบต์ (เทียบจริงแล้ว ไม่ได้ดูแค่ชื่อ)"],
                                      [True, "ตัวที่เก็บไว้จะไม่ถูกแตะ และก่อนลบ/ย้ายจะเทียบซ้ำอีกครั้ง"]],
                          "confidence": "high", "busy": [], "closed": [],
                          "why": "สำเนาที่ซ้ำจริงลบได้โดยไม่เสียข้อมูล เพราะยังมีตัวที่เก็บไว้เหลืออยู่",
                          "note": "เก็บไว้: " + keeper + " | จะย้าย/ลบ: " + ", ".join(os.path.basename(c["p"]) for c in items),
                          "actions": ["quarantine", "delete"], "state": ""})
    found.sort(key=lambda f: -f["size"])
    notdup.sort(key=lambda x: x[0])
    return found, notdup


# ================================================================ สแกนทั้งหมด + รายงาน .md
def strip_h2(lines):
    out = [ln for ln in lines if not ln.startswith("## ")]
    while out and not out[0].strip():
        out.pop(0)
    return out


def sec(key, emoji, title, lines, size=0, note=""):
    return {"key": key, "emoji": emoji, "title": title, "md": "\n".join(strip_h2(lines)), "size": size, "note": note}


def vm_section(vms, ghosts, roots):
    L = [f"สแกนใน: {', '.join('`' + r + '`' for r in roots) or '(ไม่พบโฟลเดอร์ VM)'}", ""]
    if vms:
        L += table(["VM", "รวม", "Disk หลัก", "Snapshot", "Suspend (RAM)", "Log", "แก้ไขล่าสุด"],
                   [(b["name"] + (" 🔒" if b["locked"] else ""), human(b["total"]), human(b["disk"]),
                     human(b["snap"]) + (f" ({b['snaps']} ชั้น)" if b["snaps"] else ""), human(b["suspend"]),
                     human(b["logs"]), fmt_date(b["mtime"])) for b in vms])
        L.append("")
        for b in vms:
            if b["snap"] > 2 * GB:
                L.append(f"- 📸 **{b['name']}** มี snapshot {human(b['snap'])} ถ้าไม่ได้ใช้แล้ว ลบผ่าน VM > Snapshot > Snapshot Manager")
            if b["suspend"] > GB:
                L.append(f"- 💤 **{b['name']}** มีสถานะ suspend ค้าง {human(b['suspend'])} เปิด VM ขึ้นมาแล้ว Shut Down จะเคลียร์ให้")
        L += ["", "> 🔒 = มีไฟล์ .lck อยู่ (VM กำลังเปิด/ปิดไม่สมบูรณ์) | ลบไฟล์ข้างใน VM แล้วไฟล์ .vmdk จะไม่หดเอง "
                  "ต้อง Compact (VM settings > Hard Disk > Utilities) ใช้ได้เมื่อ disk ไม่ได้ preallocate", ""]
    else:
        L += ["ไม่พบ VM", ""]
    if ghosts:
        L += ["**รายการใน Library ของ VMware ที่ชี้ไปหาไฟล์ที่ไม่มีแล้ว:**", ""]
        L += [f"- {'👻' if g['state'] == 'ghost' else '🔌'} {g['name']} — `{g['vmx']}` — {g['why']}" for g in ghosts]
        L.append("")
    return L


def run_scan(opts):
    s = {"time": datetime.now().isoformat(timespec="seconds"), "findings": [], "ghosts": [], "sections": [],
         "vm_roots": []}
    F = s["findings"]
    step("สแกน temp/cache ที่ลบได้เลย...")
    for r in all_rules():
        f = scan_rule(r)
        if f:
            F.append(f)

    L, size = collect_recycle_bin()
    s["sections"].append(sec("rb", "🗑️", "Recycle Bin (น้องแมวไม่แตะ)", L, size))
    L, size = collect_dev_caches()
    s["sections"].append(sec("dev", "🧰", "Dev cache ที่เครื่องมือ dev เก็บไว้", L, size))
    L, size = collect_vhdx_docker(opts.get("skip_wsl", False))
    s["sections"].append(sec("vhdx", "🐳", "WSL / Docker (ไฟล์ดิสก์เสมือน)", L, size))

    step("สแกน VMware ฝั่ง host...")
    vms, ghosts, orphans, roots = vmware_scan()
    s["ghosts"], s["vm_roots"] = ghosts, roots
    F.extend(orphans)
    s["sections"].append(sec("vm", "💻", "VMware (ฝั่ง host)", vm_section(vms, ghosts, roots), sum(b["total"] for b in vms)))

    entries = read_uninstall_entries()
    step("หาเศษของโปรแกรมที่ถอนไปแล้ว...")
    F.extend(leftover_findings(entries))
    rg = registry_ghosts(entries)
    if rg:
        L = ["รายการติดตั้งที่ยังอยู่ใน registry แต่โฟลเดอร์ติดตั้งหายไปแล้ว (MAR JFM **ไม่แตะ registry** ลบผ่าน Settings > Apps หรือ Revo/Geek Uninstaller ได้):", ""]
        L += [f"- 👻 **{n}** — `{p}`" for n, p in rg[:60]]
        s["sections"].append(sec("reg", "👻", "รายการติดตั้งผีใน registry", L, 0))

    if not opts.get("skip_dups"):
        step("ตรวจไฟล์ซ้ำ (ชื่อลงท้าย (1) (2) - Copy แล้วเทียบเนื้อหาจริง)...")
        droots = [r for r in opts.get("dup_roots", []) if r and os.path.isdir(r)] or dup_default_roots()
        dups, notdup = dup_scan(droots)
        F.extend(dups)
        L = [f"ตรวจใน: {', '.join('`' + r + '`' for r in droots)}", "",
             "ไฟล์ที่ **ชื่อ** ลงท้ายเหมือนสำเนา แต่ตรวจแล้วไม่ซ้ำจริง MAR JFM จะไม่แตะไฟล์เหล่านี้:", ""]
        L += table(["ไฟล์", "ทำไมถึงไม่ถือว่าซ้ำ"], [(f"`{p}`", w) for p, w in notdup[:150]]) if notdup else ["ไม่มี"]
        if len(notdup) > 150:
            L.append(f"\n...และอีก {len(notdup) - 150} ไฟล์")
        s["sections"].append(sec("dupinfo", "🔎", "ชื่อคล้ายสำเนา แต่ไม่ซ้ำจริง (ไม่แตะ)", L, 0))

    roots_p = [r for r in opts.get("roots", []) if r] or [os.path.expanduser("~")]
    L, size = collect_stale_projects(roots_p, 90, 50)
    s["sections"].append(sec("proj", "🧸", "โปรเจกต์เก่าที่มีของสร้างใหม่ได้ค้างอยู่", L, size))
    L, size = collect_unused_apps(entries, 150, 180)
    s["sections"].append(sec("unused", "🎀", "โปรแกรมที่ดูเหมือนไม่ได้ใช้นานแล้ว (เดา)", L, size))
    L = ["## x"] + collect_pip() + collect_other_packages(opts.get("skip_wsl", False))
    s["sections"].append(sec("pkgs", "📦", "Package ที่ติดตั้งไว้ (เผื่อลืมลบ)", L))
    s["sections"].append(sec("sys", "🧱", "ไฟล์ระบบขนาดใหญ่", collect_system_files()))
    if opts.get("big_files"):
        s["sections"].append(sec("big", "🐘", "ไฟล์ใหญ่สุดในไดรฟ์", collect_big_files()))
    return s


def public_finding(f):
    return {k: v for k, v in f.items() if k != "items"}


# ---- รายงาน .md สไตล์น้องแมว
DIV = "🌈 ✨ 🌸 ✨ 🌈"
RISK = {"safe": "🟢 ปลอดภัย", "recoverable": "🟡 สร้างใหม่ได้", "review": "🔴 ดูเอง"}


def _bar(v, mx, w=10):
    n = round(w * v / mx) if mx else 0
    return "▰" * n + "▱" * (w - n)


def build_report_md(scan, free):
    F = scan["findings"]
    rules = [f for f in F if f["kind"] == "rule"]
    left_hi = [f for f in F if f["kind"] == "leftover" and f["confidence"] == "high"]
    left_lo = [f for f in F if f["kind"] == "leftover" and f["confidence"] != "high"]
    orph = [f for f in F if f["kind"] == "orphan"]
    dups = [f for f in F if f["kind"] == "dup"]
    secs = {x["key"]: x for x in scan["sections"]}
    rows = [("🧹 ล้างได้เลย (temp/cache)", sum(f["size"] for f in rules), "กดล้างในแอปได้เลย"),
            ("🧸 เศษแอปที่มั่นใจ", sum(f["size"] for f in left_hi), "ย้ายเข้า quarantine ในแอป"),
            ("🔍 เศษแอปที่ไม่แน่ใจ", sum(f["size"] for f in left_lo), "เปิดดูเองก่อน"),
            ("💻 โฟลเดอร์กำพร้าของ VM", sum(f["size"] for f in orph), "quarantine / ดูเอง"),
            ("🗂️ ไฟล์ซ้ำที่ยืนยันแล้ว", sum(f["size"] for f in dups), "ย้ายเข้า quarantine ในแอป"),
            ("🗑️ Recycle Bin", secs.get("rb", {}).get("size", 0), "เปิดดูแล้วลบเอง"),
            ("🧰 Dev cache", secs.get("dev", {}).get("size", 0), "ใช้คำสั่งในหมวด dev"),
            ("🐳 WSL/Docker .vhdx", secs.get("vhdx", {}).get("size", 0), "ต้อง compact"),
            ("🧸 โปรเจกต์เก่า", secs.get("proj", {}).get("size", 0), "ลบ node_modules/venv ที่ค้าง")]
    mx = max([r[1] for r in rows] + [1])
    L = ["# 🌈 MAR JFM — รายงานน้องแมวสำรวจเครื่อง 🐱✨", "",
         f"> 💖 สร้างเมื่อ {datetime.now():%Y-%m-%d %H:%M} · พื้นที่ว่างไดรฟ์ {drive_root()}: **{human(free)}**", "",
         "> [!tip] น้องแมวบอกว่า...",
         "> ไฟล์นี้เป็น **รายงาน** นะ ทุกอย่างที่มี `[ ]` คุณเป็นคนตัดสินใจเอง MAR JFM ไม่ลบอะไรเลย นอกจากที่คุณกดยืนยันในแอป "
         "และของที่ย้ายเข้า quarantine ยังกู้คืนได้ 🐾", "", DIV, "", "## 🍓 สรุปภาพรวม", ""]
    L += table(["หมวด", "ขนาดโดยประมาณ", "สัดส่วน", "ทำอะไรต่อ"], [(a, human(b), _bar(b, mx), c) for a, b, c in rows])
    L += ["", "> ตัวเลขแต่ละหมวดอาจซ้อนกันบางส่วน อย่าเอามาบวกกันตรง ๆ", "", DIV, ""]

    L += ["## 🧹 1. ล้างได้เลย (ขยะปลอดภัย)", ""]
    if rules:
        L += table(["สถานะ", "รายการ", "ขนาด", "หมายเหตุ"],
                   [(RISK[f["risk"]], f["title"], human(f["size"]),
                     ("⏸️ ปิด " + ", ".join(f["busy"]) + " ก่อน" if f["busy"] else f["note"] or f["why"])) for f in rules])
    else:
        L.append("ไม่พบอะไรให้ล้าง สะอาดเอี่ยม ✨")
    L += ["", DIV, "", "## 🧸 2. เศษแอปที่ถอนไปแล้ว", ""]
    if not (left_hi or left_lo):
        L.append("ไม่พบเศษที่เข้าข่าย 🎉")
    for f in left_hi + left_lo:
        L.append(f"- [ ] {'🟢 **มั่นใจ**' if f['confidence'] == 'high' else '🟡 **ไม่แน่ใจ**'} — `{f['paths'][0]}` — **{human(f['size'])}**")
        L += [f"  - {'✅' if ok else '❌'} {txt}" for ok, txt in f["reasons"]]
        if f.get("note"):
            L.append(f"  - ไฟล์ใหญ่สุด: {f['note']}")
    L += ["", DIV, ""]

    L += ["## 🗂️ 3. ไฟล์ซ้ำ (เทียบเนื้อหาจริงแล้ว)", ""]
    if not dups:
        L.append("ไม่พบไฟล์ซ้ำที่ยืนยันได้ 🎉")
    for f in dups:
        L.append(f"- [ ] 🟢 **ซ้ำจริง** — {f['title']} — ย้าย/ลบได้ **{human(f['size'])}**")
        L.append(f"  - เก็บไว้: `{f['items'][0]['keeper']}`")
        L += [f"  - จะย้าย/ลบ: `{i['p']}`" for i in f["items"][:8]]
    L += ["", DIV, ""]
    order = ["rb", "dev", "vhdx", "vm", "reg", "proj", "unused", "dupinfo", "pkgs", "sys", "big"]
    n = 4
    for key in order:
        x = secs.get(key)
        if not x:
            continue
        L += [f"## {x['emoji']} {n}. {x['title']}", ""]
        n += 1
        if key == "vm" and orph:
            L += ["**โฟลเดอร์กำพร้า (มีไฟล์ VM แต่ไม่มี .vmx):**", ""]
            for f in orph:
                L.append(f"- [ ] {'🟢 **มั่นใจ**' if f['confidence'] == 'high' else '🟡 **ไม่แน่ใจ**'} — `{f['paths'][0]}` — **{human(f['size'])}**")
                L += [f"  - {'✅' if ok else '❌'} {txt}" for ok, txt in f["reasons"]]
            L.append("")
        L += [x["md"], "", DIV, ""]
    L += ["## 🐱 ฝากไว้", "",
          "- ของที่ย้ายเข้า quarantine อยู่ที่โฟลเดอร์ `" + QNAME + "` (บน Desktop หรือรากไดรฟ์) กู้คืนได้จากแอป",
          "- ตัวเลขเป็นการประมาณ ไฟล์ที่ถูกใช้งานอยู่จะถูกข้ามตอนลบ",
          "- รายงานนี้อาจมีชื่อโปรแกรม/path ในเครื่องคุณ ระวังตอนส่งให้คนอื่น", "", "💖 MAR JFM — Magical Adorable Rainbows Junk File Manager"]
    return "\n".join(L)


def write_report(scan, free):
    path = J(get_desktop(), f"MAR_JFM_report_{datetime.now():%Y-%m-%d_%H%M}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(build_report_md(scan, free))
    return path



UI_HTML = r'''<!doctype html>
<html lang="th"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MAR JFM</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg%20viewBox=%220%200%20300%20190%22%20xmlns=%22http://www.w3.org/2000/svg%22%3E%3Cpath%20d=%22M60.5%2C127.6%20L70.4%2C105.6%20C137.5%2C53.9%20198.0%2C17.6%20259.6%2C13.8%20C279.4%2C14.3%20289.3%2C41.2%20287.7%2C59.4%20C225.5%2C60.5%20159.5%2C79.8%20108.9%2C114.4%20L82.5%2C143.0%20Z%22%20fill=%22%239B40C4%22/%3E%3Cpath%20d=%22M70.4%2C121.0%20L108.9%2C114.4%20C159.5%2C79.8%20225.5%2C60.5%20287.7%2C59.4%20C292.6%2C79.8%20293.2%2C99.0%20289.9%2C113.3%20C225.5%2C105.6%20162.2%2C115.5%20107.8%2C141.9%20L71.5%2C151.2%20Z%22%20fill=%22%2335D9A1%22/%3E%3Cpath%20d=%22M74.2%2C134.8%20L107.8%2C141.9%20C162.2%2C115.5%20225.5%2C105.6%20289.9%2C113.3%20C289.3%2C134.8%20286.0%2C156.8%20277.8%2C161.2%20C225.5%2C145.8%20159.5%2C143.0%20105.6%2C159.5%20L74.2%2C165.0%20Z%22%20fill=%22%23F28434%22/%3E%3Cpolygon%20points=%2262.8%2C98.1%2077.6%2C120.5%20104.3%2C122.0%2087.5%2C142.9%2094.3%2C168.8%2069.3%2C159.4%2046.8%2C173.8%2048.0%2C147.1%2027.3%2C130.1%2053.1%2C123.1%22%20fill=%22%23F5DC6E%22%20stroke=%22%23F5DC6E%22%20stroke-width=%2224%22%20stroke-linejoin=%22round%22/%3E%3C/svg%3E">
<style>
:root{--strawberry:#FF6082;--cotton:#FFE4F6;--grape:#B26CFF;--peri:#705EFF;--bubble:#FFB3D9;--mint:#7FE5C8;--sky:#8FD3FF;--butter:#FFE066;--plum:#3A2552;
--bg:#FFE4F6;--card:#FFF7FC;--text:#3A2552;--muted:#7A5A98;--line:#FFB3D9;--shadow:0 6px 18px rgba(178,108,255,.18)}
@media(prefers-color-scheme:dark){:root{--bg:#231533;--card:#33204A;--text:#FFE4F6;--muted:#C9A8E8;--line:#5B3F7E;--shadow:0 6px 18px rgba(0,0,0,.35)}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.55 "Segoe UI","Noto Sans Thai",system-ui,sans-serif;padding-bottom:96px}
#app{max-width:980px;margin:0 auto;padding:14px 16px}
header{display:flex;align-items:center;gap:14px;flex-wrap:wrap}
header h1{margin:0;font-size:24px;letter-spacing:.5px;background:linear-gradient(90deg,#FF6082,#B26CFF 55%,#705EFF);-webkit-background-clip:text;background-clip:text;color:transparent}header small{display:block;color:var(--muted);font-size:12px}
.sp{flex:1}
.rainbow{display:flex;height:8px;border-radius:6px;overflow:hidden;margin:12px 0}.rainbow i{flex:1}
.rainbow i:nth-child(1){background:#FF6082}.rainbow i:nth-child(2){background:#FFA64D}.rainbow i:nth-child(3){background:#FFE066}
.rainbow i:nth-child(4){background:#7FE5C8}.rainbow i:nth-child(5){background:#8FD3FF}.rainbow i:nth-child(6){background:#B26CFF}
.chip{background:var(--card);border:1.5px solid var(--line);border-radius:999px;padding:5px 14px;font-size:13px}
.btn{border:0;border-radius:999px;padding:9px 20px;font:inherit;font-weight:600;cursor:pointer;background:var(--strawberry);color:var(--plum);transition:transform .12s,filter .12s}
.btn:hover{transform:translateY(-1px);filter:brightness(1.06)}.btn:active{transform:scale(.97)}
.btn.grape{background:var(--grape)}.btn.peri{background:var(--peri);color:#fff}.btn.mint{background:var(--mint);color:#1F4D40}
.btn.ghost{background:transparent;border:1.5px solid var(--line);color:var(--text)}.btn.danger{background:#E23B62;color:#fff}
.btn[disabled]{opacity:.45;cursor:not-allowed;transform:none}
header .btn{padding:7px 14px;font-size:13.5px}
nav{display:flex;gap:8px;flex-wrap:wrap;margin:6px 0 14px}
.tab{border:1.5px solid var(--line);background:var(--card);color:var(--text);border-radius:999px;padding:7px 16px;cursor:pointer;font:inherit;font-weight:600}
.tab.on{background:var(--strawberry);border-color:var(--strawberry);color:var(--plum)}
.card{transition:transform .15s,box-shadow .15s;background:var(--card);border:1.5px solid var(--line);border-radius:18px;padding:14px 16px;box-shadow:var(--shadow);margin:0 0 12px}
.card:hover{transform:translateY(-2px);box-shadow:0 10px 24px rgba(178,108,255,.24)}
h2{font-size:17px;margin:18px 0 8px}
::-webkit-scrollbar{width:10px;height:10px}::-webkit-scrollbar-thumb{background:var(--bubble);border-radius:99px;border:2px solid var(--bg)}
body::before{content:"";position:fixed;inset:0;pointer-events:none;z-index:-1;opacity:.5;background:radial-gradient(circle at 12% 18%,rgba(255,224,102,.35) 0 3px,transparent 4px),radial-gradient(circle at 88% 12%,rgba(178,108,255,.3) 0 4px,transparent 5px),radial-gradient(circle at 78% 82%,rgba(143,211,255,.4) 0 4px,transparent 5px),radial-gradient(circle at 20% 78%,rgba(255,96,130,.3) 0 3px,transparent 4px);}h3{font-size:15px;margin:0 0 6px}
.muted{color:var(--muted)}.small{font-size:12.5px}
.hero{display:flex;gap:22px;align-items:center;flex-wrap:wrap}
.hero .cat{width:120px;height:108px}
.opts label{display:flex;gap:8px;align-items:center;margin:4px 0;cursor:pointer}
.warn{background:rgba(255,224,102,.35);border:1.5px solid var(--butter);border-radius:14px;padding:8px 12px;margin:10px 0;font-size:13.5px}
.f{display:grid;grid-template-columns:auto 1fr auto;gap:12px;align-items:start}
.f.off{opacity:.55}.f input{width:18px;height:18px;margin-top:4px;accent-color:var(--strawberry)}
.size{font-weight:700;white-space:nowrap}
.pill{display:inline-block;border-radius:999px;padding:1px 10px;font-size:12px;font-weight:600;margin-left:6px;color:var(--plum)}
.pill.safe{background:var(--mint)}.pill.recoverable,.pill.low{background:var(--butter)}.pill.review{background:var(--bubble)}.pill.high{background:var(--mint)}
.pill.done{background:var(--sky)}
.reasons{list-style:none;margin:6px 0 0;padding:0;font-size:13px}.reasons li{margin:2px 0}
details summary{cursor:pointer;font-weight:600}details .tw{margin-top:8px}
code{background:rgba(178,108,255,.16);border-radius:6px;padding:0 5px;font-size:12.5px;word-break:break-all}
pre{background:rgba(178,108,255,.14);border-radius:12px;padding:10px;overflow:auto;font-size:12.5px}
.tw{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}
th,td{text-align:left;padding:5px 9px;border-bottom:1px solid var(--line)}th{color:var(--muted);font-weight:600}
blockquote{margin:6px 0;padding:4px 12px;border-left:4px solid var(--grape);color:var(--muted)}
.prog{height:16px;border-radius:99px;background:var(--card);border:1.5px solid var(--line);overflow:hidden;margin:12px 0;box-shadow:inset 0 2px 5px rgba(178,108,255,.15)}
.prog b{display:block;height:100%;width:0;border-radius:99px;transition:width .2s linear;background:linear-gradient(90deg,#FF6082,#FFA64D,#FFE066,#7FE5C8,#8FD3FF,#B26CFF,#FF6082);background-size:300% 100%;animation:flow 3.2s linear infinite;box-shadow:0 0 12px rgba(255,96,130,.45)}
@keyframes flow{to{background-position:-300% 0}}
.log{background:rgba(178,108,255,.12);border-radius:14px;padding:10px 12px;height:210px;overflow:auto;font:12.5px/1.6 ui-monospace,Consolas,monospace;white-space:pre-wrap}
#bar{position:fixed;left:50%;bottom:16px;transform:translateX(-50%);display:none;gap:10px;align-items:center;background:var(--card);border:1.5px solid var(--line);border-radius:999px;padding:8px 10px 8px 20px;box-shadow:var(--shadow);z-index:5;max-width:94vw;flex-wrap:wrap}
#modal{position:fixed;inset:0;background:rgba(58,37,82,.45);display:none;align-items:center;justify-content:center;z-index:9;padding:16px}
#modal .box{background:var(--card);border-radius:22px;padding:20px 22px;max-width:560px;width:100%;border:2px solid var(--line);max-height:86vh;overflow:auto}
#modal input[type=text]{width:100%;padding:8px 12px;border-radius:12px;border:1.5px solid var(--line);background:var(--bg);color:var(--text);font:inherit;margin-top:8px}
.row{display:flex;gap:10px;justify-content:flex-end;margin-top:14px;flex-wrap:wrap}
#toast{position:fixed;top:16px;left:50%;transform:translate(-50%,-90px);background:var(--mint);color:#1F4D40;padding:10px 20px;border-radius:999px;font-weight:700;box-shadow:var(--shadow);transition:transform .35s;z-index:12;max-width:92vw}
#toast.show{transform:translate(-50%,0)}#toast.err{background:var(--bubble);color:var(--plum)}
.cf{position:fixed;top:-12px;width:10px;height:14px;border-radius:3px;z-index:11;animation:fall 1.9s ease-in forwards}
@keyframes fall{to{transform:translateY(105vh) rotate(540deg);opacity:.9}}
.cat .heyes{display:none}.cat.happy .eyes{display:none}.cat.happy .heyes{display:inline}
.cat .eye{transform-box:fill-box;transform-origin:center;animation:blink 4.2s infinite}
.cat.scan .eye{animation:look 1s infinite}
@keyframes blink{0%,94%,100%{transform:scaleY(1)}97%{transform:scaleY(.1)}}
@keyframes look{0%,100%{transform:translateX(-2px)}50%{transform:translateX(2px)}}
.spark{transform-box:fill-box;transform-origin:center;animation:tw 1.6s ease-in-out infinite}
@keyframes tw{0%,100%{transform:scale(.6) rotate(0);opacity:.6}50%{transform:scale(1.15) rotate(25deg);opacity:1}}
.cat{width:52px;height:47px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px}@media(max-width:700px){.grid2{grid-template-columns:1fr}}
textarea,select{width:100%;padding:8px 12px;border-radius:12px;border:1.5px solid var(--line);background:var(--bg);color:var(--text);font:inherit}
</style></head><body>
<div id="app">
<header>
<svg id="cat" class="cat" viewBox="0 0 100 90" aria-label="MAR the cat">
<polygon points="14,38 18,6 44,24" fill="#FFB3D9" stroke="#3A2552" stroke-width="3" stroke-linejoin="round"/>
<polygon points="86,38 82,6 56,24" fill="#FFB3D9" stroke="#3A2552" stroke-width="3" stroke-linejoin="round"/>
<polygon points="21,28 22,15 34,24" fill="#FF6082"/><polygon points="79,28 78,15 66,24" fill="#FF6082"/>
<ellipse cx="50" cy="52" rx="40" ry="34" fill="#FFF7FC" stroke="#3A2552" stroke-width="3"/>
<g class="eyes"><ellipse class="eye" cx="35" cy="50" rx="4.5" ry="6" fill="#3A2552"/><ellipse class="eye" cx="65" cy="50" rx="4.5" ry="6" fill="#3A2552"/></g>
<g class="heyes" fill="none" stroke="#3A2552" stroke-width="3" stroke-linecap="round"><path d="M29 53 q6 -10 12 0"/><path d="M59 53 q6 -10 12 0"/></g>
<ellipse cx="24" cy="62" rx="6" ry="4" fill="#FF6082" opacity=".45"/><ellipse cx="76" cy="62" rx="6" ry="4" fill="#FF6082" opacity=".45"/>
<path d="M46 59 L54 59 L50 64 Z" fill="#FF6082"/>
<path d="M50 64 q-5 7 -10 3 M50 64 q5 7 10 3" stroke="#3A2552" stroke-width="2.5" fill="none" stroke-linecap="round"/>
<path d="M14 56 l-10 -3 M14 62 l-10 3 M86 56 l10 -3 M86 62 l10 3" stroke="#3A2552" stroke-width="2" stroke-linecap="round"/>
<polygon class="spark" points="88,8 90,14 96,15 91,19 93,25 88,21 83,25 85,19 80,15 86,14" fill="#FFE066" stroke="#3A2552" stroke-width="1.5"/>
</svg>
<div><h1>MAR JFM</h1><small>Magical Adorable Rainbows · Junk File Manager</small></div>
<div class="sp"></div><span class="chip" id="free"></span>
<button class="btn ghost" id="bAdmin" style="display:none" title="เปิดแอปใหม่แบบ Administrator">🛡️ Admin</button>
<button class="btn ghost" id="bReport" style="display:none" title="บันทึกรายงาน .md ไว้บน Desktop">📝 รายงาน .md</button>
<button class="btn ghost" id="bQuit">ปิดแอป</button>
</header>
<div class="rainbow"><i></i><i></i><i></i><i></i><i></i><i></i></div>
<nav id="nav"></nav>
<main id="view"></main>
</div>
<div id="bar"></div><div id="modal"><div class="box" id="mbox"></div></div><div id="toast"></div>
<script>
const TOKEN="__TOKEN__";
const RB=`<svg viewBox="0 0 300 190" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="rainbow shooting star"><path d="M60.5,127.6 L70.4,105.6 C137.5,53.9 198.0,17.6 259.6,13.8 C279.4,14.3 289.3,41.2 287.7,59.4 C225.5,60.5 159.5,79.8 108.9,114.4 L82.5,143.0 Z" fill="#9B40C4"/><path d="M70.4,121.0 L108.9,114.4 C159.5,79.8 225.5,60.5 287.7,59.4 C292.6,79.8 293.2,99.0 289.9,113.3 C225.5,105.6 162.2,115.5 107.8,141.9 L71.5,151.2 Z" fill="#35D9A1"/><path d="M74.2,134.8 L107.8,141.9 C162.2,115.5 225.5,105.6 289.9,113.3 C289.3,134.8 286.0,156.8 277.8,161.2 C225.5,145.8 159.5,143.0 105.6,159.5 L74.2,165.0 Z" fill="#F28434"/><polygon points="62.8,98.1 77.6,120.5 104.3,122.0 87.5,142.9 94.3,168.8 69.3,159.4 46.8,173.8 48.0,147.1 27.3,130.1 53.1,123.1" fill="#F5DC6E" stroke="#F5DC6E" stroke-width="24" stroke-linejoin="round"/></svg>`;
const $=s=>document.querySelector(s);
const esc=s=>String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const hs=n=>{n=+n||0;const u=["B","KB","MB","GB","TB"];let i=0;while(n>=1024&&i<4){n/=1024;i++}return(i?n.toFixed(2):n)+" "+u[i]};
async function api(p,b){let r;try{r=await fetch(p,{method:"POST",headers:{"X-Token":TOKEN,"Content-Type":"application/json"},body:JSON.stringify(b||{})})}
  catch(e){throw new Error("เชื่อมต่อแอปไม่ได้ (แอปอาจถูกปิดหรือเปิดใหม่ไปแล้ว)")}
  let j={};try{j=await r.json()}catch(e){}if(!r.ok)throw new Error(j.error||("HTTP "+r.status));return j}
const S={st:null,scan:null,tab:"clean",sel:{clean:new Set(),left:new Set(),ghost:new Set(),dup:new Set()},q:null,busy:false};
const RISK={safe:"🟢 ปลอดภัย",recoverable:"🟡 สร้างใหม่ได้",review:"🔴 ดูเอง"};
const mood=m=>{$("#cat").setAttribute("class","cat "+m)};
function toast(t,err){const e=$("#toast");e.textContent=t;e.className="show"+(err?" err":"");clearTimeout(toast.t);toast.t=setTimeout(()=>e.className="",err?5200:3200)}
function confetti(){const c=["#FF6082","#FFA64D","#FFE066","#7FE5C8","#8FD3FF","#B26CFF"];
  for(let i=0;i<46;i++){const d=document.createElement("div");d.className="cf";d.style.left=Math.random()*100+"vw";d.style.background=c[i%6];
  d.style.animationDelay=Math.random()*.5+"s";document.body.appendChild(d);setTimeout(()=>d.remove(),2600)}}
function ask({title,html,ok="ตกลง",danger=false,word=null}){return new Promise(res=>{
  $("#mbox").innerHTML=`<h3>${title}</h3><div>${html}</div>${word?`<input type="text" id="mw" placeholder='พิมพ์คำว่า "${word}" เพื่อยืนยัน' autocomplete="off">`:""}
  <div class="row"><button class="btn ghost" id="mc">ยกเลิก</button><button class="btn ${danger?"danger":""}" id="mo" ${word?"disabled":""}>${ok}</button></div>`;
  $("#modal").style.display="flex";const done=v=>{$("#modal").style.display="none";res(v)};
  $("#mc").onclick=()=>done(false);$("#mo").onclick=()=>done(word?$("#mw").value.trim():true);
  if(word)$("#mw").oninput=e=>{$("#mo").disabled=e.target.value.trim()!==word};$("#mc").focus()})}
function cells(l){return l.replace(/^\||\|$/g,"").split(/(?<!\\)\|/).map(c=>c.trim().replace(/\\\|/g,"|"))}
function md(src){const L=src.split("\n"),out=[];let i=0;
  const inl=t=>esc(t).replace(/`([^`]+)`/g,"<code>$1</code>").replace(/\*\*([^*]+)\*\*/g,"<b>$1</b>");
  while(i<L.length){const l=L[i];
    if(l.startsWith("```")){const b=[];i++;while(i<L.length&&!L[i].startsWith("```")){b.push(L[i]);i++}i++;out.push("<pre>"+esc(b.join("\n"))+"</pre>");continue}
    if(/^\|/.test(l)&&/^\|[\s:|-]+\|?$/.test(L[i+1]||"")){const h=cells(l);i+=2;const r=[];while(i<L.length&&/^\|/.test(L[i])){r.push(cells(L[i]));i++}
      out.push('<div class="tw"><table><thead><tr>'+h.map(c=>"<th>"+inl(c)+"</th>").join("")+"</tr></thead><tbody>"+r.map(x=>"<tr>"+x.map(c=>"<td>"+inl(c)+"</td>").join("")+"</tr>").join("")+"</tbody></table></div>");continue}
    const h=l.match(/^#{3,4}\s+(.*)/);if(h){out.push("<h3>"+inl(h[1])+"</h3>");i++;continue}
    if(/^\s*-\s/.test(l)){const it=[];while(i<L.length&&/^\s*-\s/.test(L[i])){it.push(L[i].replace(/^\s*-\s(\[ \]\s)?/,""));i++}out.push("<ul>"+it.map(t=>"<li>"+inl(t)+"</li>").join("")+"</ul>");continue}
    if(l.startsWith(">")){out.push("<blockquote>"+inl(l.replace(/^>\s?/,""))+"</blockquote>");i++;continue}
    if(l.trim())out.push("<p>"+inl(l)+"</p>");i++}
  return out.join("")}
async function poll(jid,onLog){let since=0;for(;;){const j=await api("/api/job",{job:jid,since});since=j.n;(j.log||[]).forEach(onLog);
  if(onLog.pct)onLog.pct(j.pct);if(j.done){if(j.error)throw new Error(j.error);return j.result}await new Promise(r=>setTimeout(r,450))}}
function freeChip(f){$("#free").textContent="💾 ว่าง "+hs(f)+(S.st?" · "+S.st.drive:"")}
async function refreshState(){S.st=await api("/api/state");freeChip(S.st.free);$("#bAdmin").style.display=S.st.admin?"none":""}
async function elevate(){if(!await ask({title:"🛡️ เปิดแบบ Administrator?",html:"<p>แอปจะปิดแล้วเปิดใหม่ในโหมด Admin (Windows จะถามสิทธิ์ครั้งหนึ่ง) ผลสแกนตอนนี้จะหาย ต้องสแกนใหม่</p>",ok:"เปิดแบบ Admin"}))return;
  try{await api("/api/elevate");document.body.innerHTML="<p style='padding:40px'>กำลังเปิดแอปแบบ Admin ในหน้าต่างใหม่ 🛡️🐱 หน้าต่างนี้จะปิดเอง</p>";setTimeout(()=>window.close(),300)}catch(e){toast(e.message,1)}}
$("#bAdmin").onclick=elevate;
function nav(){const f=S.scan?S.scan.findings:[];const nD=f.filter(x=>x.kind==="dup"&&!x.state).length;const nL=f.filter(x=>x.kind!=="rule"&&x.kind!=="dup"&&!x.state).length+S.scan.ghosts.filter(g=>g.state==="ghost").length;
  const T=[["clean","🧹 ล้างได้เลย"],["left","🧸 เศษที่ตรวจเจอ"+(nL?` (${nL})`:"")],["dup","🗂️ ไฟล์ซ้ำ"+(nD?` (${nD})`:"")],["info","📚 ข้อมูลเพิ่มเติม"],["q","🐾 Quarantine"],["set","⚙️ ตั้งค่า"]];
  $("#nav").innerHTML=T.map(t=>`<button class="tab ${S.tab===t[0]?"on":""}" data-t="${t[0]}">${t[1]}</button>`).join("");
  $("#nav").querySelectorAll(".tab").forEach(b=>b.onclick=()=>{S.tab=b.dataset.t;render()})}
function card(f,sel){const can=f.actions.length&&!f.state&&!(f.busy&&f.busy.length);
  const st=f.state?`<span class="pill done">${{deleted:"✓ ลบแล้ว",quarantined:"✓ ย้ายเข้า quarantine แล้ว",partial:"◐ ทำได้บางส่วน"}[f.state]||f.state}</span>`:"";
  const conf=f.confidence?`<span class="pill ${f.confidence}">${f.confidence==="high"?"🟢 มั่นใจ":"🟡 ไม่แน่ใจ"}</span>`:`<span class="pill ${f.risk}">${RISK[f.risk]}</span>`;
  const rs=f.reasons?`<ul class="reasons">${f.reasons.map(r=>`<li>${r[0]?"✅":"❌"} ${esc(r[1])}</li>`).join("")}</ul>`:"";
  const busy=f.busy&&f.busy.length?`<div class="warn">⏸️ ปิด ${esc(f.busy.join(", "))} ก่อน แล้วสแกนใหม่</div>`:"";
  const paths=(f.paths||[]).map(p=>`<div><code>${esc(p)}</code> <a href="#" data-open="${esc(p)}">เปิดโฟลเดอร์</a></div>`).join("");
  return `<div class="card f ${can?"":"off"}"><input type="checkbox" data-id="${esc(f.id)}" ${can?"":"disabled"} ${sel.has(f.id)?"checked":""}>
  <div><b>${esc(f.title)}</b> ${conf} ${st}<div class="muted small">${esc(f.desc)}</div>${rs}${busy}
  <details><summary class="small muted">รายละเอียด</summary><div class="small">${esc(f.why||"")}${f.note?"<br>"+esc(f.note):""}${paths}</div></details></div>
  <div class="size">${hs(f.size)}</div></div>`}
function bindCards(sel){document.querySelectorAll("input[data-id]").forEach(c=>c.onchange=()=>{c.checked?sel.add(c.dataset.id):sel.delete(c.dataset.id);bar()});
  document.querySelectorAll("[data-open]").forEach(a=>a.onclick=async e=>{e.preventDefault();try{await api("/api/open",{path:a.dataset.open})}catch(x){toast(x.message,1)}})}
function byId(id){return S.scan.findings.find(f=>f.id===id)}
function bar(){const b=$("#bar");let sel=null,html="";
  if(S.tab==="clean"){sel=S.sel.clean;const ids=[...sel];if(ids.length)html=`<span><b>${ids.length}</b> รายการ · ${hs(ids.reduce((a,i)=>a+byId(i).size,0))}</span><button class="btn" id="aDel">🧹 ลบที่เลือก</button>`}
  if(S.tab==="left"){sel=S.sel.left;const ids=[...sel];if(ids.length)html=`<span><b>${ids.length}</b> รายการ · ${hs(ids.reduce((a,i)=>a+byId(i).size,0))}</span><button class="btn mint" id="aQ">📦 ย้ายเข้า quarantine</button><button class="btn danger" id="aDel2">🗑️ ลบจริง</button>`}
  if(S.tab==="dup"){sel=S.sel.dup;const ids=[...sel];if(ids.length)html=`<span><b>${ids.length}</b> ชุด · ${hs(ids.reduce((a,i)=>a+byId(i).size,0))}</span><button class="btn mint" id="aQ3">📦 ย้ายสำเนาเข้า quarantine</button><button class="btn danger" id="aDel3">🗑️ ลบสำเนา</button>`}
  b.style.display=html?"flex":"none";b.innerHTML=html;
  if($("#aDel"))$("#aDel").onclick=()=>act("delete",[...S.sel.clean]);
  if($("#aQ"))$("#aQ").onclick=()=>act("quarantine",[...S.sel.left]);
  if($("#aDel2"))$("#aDel2").onclick=()=>act("delete",[...S.sel.left]);
  if($("#aQ3"))$("#aQ3").onclick=()=>act("quarantine",[...S.sel.dup]);
  if($("#aDel3"))$("#aDel3").onclick=()=>act("delete",[...S.sel.dup])}
async function act(mode,ids){const fs=ids.map(byId);const tot=fs.reduce((a,f)=>a+f.size,0);const hard=mode==="delete"&&fs.some(f=>f.kind!=="rule");
  const list="<ul>"+fs.slice(0,8).map(f=>`<li>${esc(f.title)} — ${hs(f.size)}</li>`).join("")+(fs.length>8?`<li>...และอีก ${fs.length-8} รายการ</li>`:"")+"</ul>";
  const html=mode==="quarantine"?`<p>ย้ายไปเก็บไว้ในโฟลเดอร์ quarantine ก่อน ยังกู้คืนได้ (พื้นที่จะคืนตอนกด "ล้างถาวร" หรือถ้าตั้งไดรฟ์ quarantine เป็นไดรฟ์อื่น)</p>${list}<p><b>รวม ${hs(tot)}</b></p>`
   :`<p>${hard?"⚠️ <b>ลบจริง กู้คืนไม่ได้</b> ":"ลบรายการเหล่านี้ (เป็นไฟล์ที่ระบบ/โปรแกรมสร้างใหม่ได้เอง) "}</p>${list}<p><b>รวม ${hs(tot)}</b></p>`;
  const r=await ask({title:mode==="quarantine"?"📦 ย้ายเข้า quarantine?":"🗑️ ยืนยันการลบ",html,ok:mode==="quarantine"?"ย้ายเลย":"ลบเลย",danger:mode==="delete",word:hard?"ลบ":null});
  if(!r)return;mood("scan");bar();
  try{const {job}=await api("/api/act",{ids,mode,confirm:hard?r:""});$("#bar").style.display="none";toast("น้องแมวกำลังทำงาน... 🐾");
    const out=await poll(job,()=>{});mood("happy");confetti();const n=out.freed+out.moved;
    toast(`เสร็จแล้ว! ${mode==="quarantine"?"ย้ายออกแล้ว ":"ได้พื้นที่คืน "}${hs(n)} ✨`);
    if(out.errors.length||out.skipped.length)await ask({title:"มีบางรายการที่ข้าม",html:"<ul>"+[...out.errors,...out.skipped].slice(0,12).map(x=>`<li class="small">${esc(x)}</li>`).join("")+"</ul>",ok:"โอเค"});
    ids.forEach(i=>{S.sel.clean.delete(i);S.sel.left.delete(i);S.sel.dup.delete(i)});await loadResult();setTimeout(()=>mood("idle"),2500)}
  catch(e){mood("idle");toast(e.message,1)}render()}
async function loadResult(){const r=await api("/api/result");S.scan=r.scan;freeChip(r.free);$("#bReport").style.display=S.scan?"":"none"}
function viewHome(){$("#nav").innerHTML="";$("#bar").style.display="none";const s=S.st.settings;
  $("#view").innerHTML=`<div class="card hero"><div style="width:230px;max-width:100%">${RB}</div>
  <div style="flex:1;min-width:260px"><h2 style="margin-top:0">สวัสดี! ฉันคือน้อง MAR 🐱🌈</h2>
  <p>จะสแกนเครื่องคุณแบบ <b>อ่านอย่างเดียว</b> ก่อน ยังไม่ลบอะไรทั้งนั้น แล้วค่อยให้คุณเลือกเองว่าจะล้างอะไร ของที่ไม่แน่ใจจะอยู่ในรายงาน .md บน Desktop ให้ตัดสินใจเอง</p>
  <button class="btn" id="go">🔍 เริ่มสแกนเลย</button></div></div>
  <div class="card opts"><h3>ตัวเลือกการสแกน</h3>
  <label><input type="checkbox" id="oW" ${s.skip_wsl?"checked":""}> ข้าม WSL/Docker (ถ้าไม่ได้ใช้ หรืออยากให้เร็วขึ้น)</label>
  <label><input type="checkbox" id="oB" ${s.big_files?"checked":""}> สแกนไฟล์ใหญ่สุดทั้งไดรฟ์ด้วย (ช้ามาก)</label>
  <label><input type="checkbox" id="oD" ${s.skip_dups?"checked":""}> ข้ามการตรวจไฟล์ซ้ำ</label>
  <p class="muted small">โฟลเดอร์โปรเจกต์และโฟลเดอร์ VM ตั้งได้ที่แท็บ "ตั้งค่า" (ค่าเริ่มต้น: โฟลเดอร์ home ของคุณ)</p></div>
  ${S.st.admin?"":`<div class="warn">⚠️ ยังไม่ได้เปิดแอปแบบ Administrator ตัวเลข Recycle Bin/ไฟล์ระบบอาจไม่ครบ และ temp ของ Windows บางส่วนจะลบไม่ได้ <button class="btn peri" id="goAdmin" style="margin-left:8px;padding:4px 14px">🛡️ เปิดแบบ Admin</button></div>`}
  <p class="muted small">🔒 ทำงานในเครื่องคุณเท่านั้น (127.0.0.1) ไม่ส่งข้อมูลออกอินเทอร์เน็ต</p>`;
  $("#go").onclick=startScan;if($("#goAdmin"))$("#goAdmin").onclick=elevate;
  $("#oW").onchange=e=>api("/api/settings",{skip_wsl:e.target.checked});$("#oB").onchange=e=>api("/api/settings",{big_files:e.target.checked});$("#oD").onchange=e=>api("/api/settings",{skip_dups:e.target.checked})}
async function startScan(){S.busy=true;mood("scan");$("#nav").innerHTML="";
  $("#view").innerHTML=`<div class="card"><h2 style="margin-top:0;display:flex;align-items:center;gap:10px"><span style="width:64px;display:inline-block">${RB}</span>น้องแมวกำลังคุ้ยหาขยะอยู่นะ... 🐾</h2><div class="prog"><b id="pb"></b></div><div class="muted small" id="pt" style="text-align:right">0%</div><div class="log" id="lg"></div>
  <p class="muted small">อ่านอย่างเดียว ไม่ลบอะไร อาจใช้เวลาหลายนาทีถ้าเครื่องมีไฟล์เยอะ</p></div>`;
  const lg=$("#lg");const f=m=>{lg.textContent+=m.replace(/^\[\.\.\] /,"✿ ")+"\n";lg.scrollTop=lg.scrollHeight};const bar={shown:0,target:0,done:false};f.pct=p=>{bar.target=p};
  const tick=setInterval(()=>{const cap=bar.done?100:Math.min(bar.target+6,96);if(bar.shown<cap)bar.shown=Math.min(cap,bar.shown+(cap-bar.shown)*0.05+0.04);
    $("#pb").style.width=bar.shown.toFixed(1)+"%";$("#pt").textContent=Math.round(bar.shown)+"%"},50);
  try{const {job}=await api("/api/scan");await poll(job,f);bar.done=true;await new Promise(r=>setTimeout(r,650));clearInterval(tick);await loadResult();await refreshState();mood("happy");confetti();toast("สแกนเสร็จแล้ว ✨");setTimeout(()=>mood("idle"),2500);
    const hi=S.scan.findings.filter(x=>x.kind==="rule").length;S.tab=hi?"clean":"info";preselect()}
  catch(e){clearInterval(tick);mood("idle");toast(e.message,1);S.busy=false;return viewHome()}
  S.busy=false;render()}
function preselect(){S.sel.clean=new Set(S.scan.findings.filter(f=>f.kind==="rule"&&f.default&&!f.state&&!(f.busy&&f.busy.length)).map(f=>f.id))}
function viewClean(){const rs=S.scan.findings.filter(f=>f.kind==="rule");const tot=rs.reduce((a,f)=>a+f.size,0);
  let h=`<div class="card"><b>🧹 ล้างได้เลย</b> <span class="muted">— temp/cache ที่ระบบสร้างใหม่ได้เอง รวม ${hs(tot)} (ติ๊กไว้ให้เฉพาะที่ปลอดภัยจริง)</span></div>`;
  if(!rs.length)h+=`<div class="card">สะอาดเอี่ยม ไม่พบอะไรให้ล้าง ✨</div>`;
  for(const g of [["temp","ขยะระบบ"],["app","แคชของแอป"],["custom","กฎที่คุณเพิ่มเอง"]]){const x=rs.filter(f=>f.group===g[0]);if(x.length)h+=`<h2>${g[1]}</h2>`+x.map(f=>card(f,S.sel.clean)).join("")}
  $("#view").innerHTML=h;bindCards(S.sel.clean)}
function viewLeft(){const fs=S.scan.findings.filter(f=>f.kind!=="rule");const gh=S.scan.ghosts;
  let h=`<div class="card"><b>🧸 เศษที่ตรวจเจอ</b> <span class="muted">— ติ๊กได้เฉพาะรายการที่ผ่านเกณฑ์ครบ (🟢 มั่นใจ) แนะนำให้ย้ายเข้า quarantine ก่อน ส่วน 🟡 ให้เปิดดูเอง</span></div>`;
  h+=`<h2>เศษแอปที่ถอนแล้ว</h2>`+(fs.filter(f=>f.kind==="leftover").map(f=>card(f,S.sel.left)).join("")||`<div class="card muted">ไม่พบเศษที่เข้าข่าย 🎉</div>`);
  h+=`<h2>VMware</h2>`+(fs.filter(f=>f.kind==="orphan").map(f=>card(f,S.sel.left)).join(""));
  const ghs=gh.filter(g=>g.state==="ghost");
  h+=`<div class="card"><h3>👻 รายการผีใน Library ของ VMware</h3>`+(gh.length?gh.map(g=>`<label class="f" style="grid-template-columns:auto 1fr;margin:6px 0"><input type="checkbox" data-g="${g.idx}" ${g.state==="ghost"?"":"disabled"} ${S.sel.ghost.has(g.idx)?"checked":""}>
   <span>${g.state==="ghost"?"👻":"🔌"} <b>${esc(g.name)}</b><br><code>${esc(g.vmx)}</code><br><span class="muted small">${esc(g.why)}</span></span></label>`).join("")
   +`<div class="row"><button class="btn peri" id="gRm" ${ghs.length?"":"disabled"}>ลบรายการผีที่เลือก</button></div><p class="muted small">แก้ไฟล์ inventory ของ VMware โดย backup ไว้ก่อนเสมอ ต้องปิด VMware ก่อน (ไม่ได้ลบไฟล์ VM และไม่ได้คืนพื้นที่ แค่ทำให้รายการสะอาด)</p>`
   :`<span class="muted">ไม่พบ ✨</span>`)+`</div>`;
  $("#view").innerHTML=h;bindCards(S.sel.left);
  document.querySelectorAll("input[data-g]").forEach(c=>c.onchange=()=>{c.checked?S.sel.ghost.add(+c.dataset.g):S.sel.ghost.delete(+c.dataset.g)});
  if($("#gRm"))$("#gRm").onclick=async()=>{const idxs=[...S.sel.ghost];if(!idxs.length)return toast("ติ๊กรายการก่อนนะ",1);
    if(!await ask({title:"ลบรายการผี?",html:`<p>จะลบ ${idxs.length} รายการออกจาก Library ของ VMware (สำรองไฟล์เดิมไว้ให้)</p>`,ok:"ลบรายการ"}))return;
    try{const r=await api("/api/ghosts_remove",{idxs});if(r.ok){toast(`ลบ ${r.removed} รายการแล้ว ✨`);S.sel.ghost.clear();await loadResult();await refreshState();}else toast(r.msg,1)}catch(e){toast(e.message,1)}
    S.scan.ghosts=S.scan.ghosts.filter(g=>!idxs.includes(g.idx)||g.state!=="ghost");render()}}
function viewDup(){const ds=S.scan.findings.filter(f=>f.kind==="dup");const tot=ds.reduce((a,f)=>a+(f.state?0:f.size),0);
  let h=`<div class="card"><b>🗂️ ไฟล์ซ้ำ</b> <span class="muted">— ชื่อลงท้ายเหมือนสำเนา เช่น <code>(1)</code> <code>- Copy</code> แล้ว <b>เทียบเนื้อหาทีละไบต์</b> ถึงขึ้นรายการ ย้าย/ลบได้ถึง ${hs(tot)} (ตัวต้นฉบับจะไม่ถูกแตะ) ส่วนที่แค่ชื่อเหมือนแต่ไม่ซ้ำจริงดูได้ในแท็บ "ข้อมูลเพิ่มเติม"</span></div>`;
  h+=ds.length?ds.map(f=>card(f,S.sel.dup)).join(""):`<div class="card muted">ไม่พบไฟล์ซ้ำที่ยืนยันได้ 🎉</div>`;
  $("#view").innerHTML=h;bindCards(S.sel.dup)}
function viewInfo(){let h=`<div class="card"><b>📚 ข้อมูลเพิ่มเติม</b> <span class="muted">— รายงานอย่างเดียว ไม่มีปุ่มลบ ตัดสินใจและจัดการเองได้ตามคำแนะนำในแต่ละหมวด</span></div>`;
  for(const s of S.scan.sections)h+=`<details class="card"><summary>${s.emoji} ${esc(s.title)}${s.size?` <span class="pill done">${hs(s.size)}</span>`:""}</summary>${md(s.md)}</details>`;
  $("#view").innerHTML=h}
async function viewQ(){const r=await api("/api/q_list");S.q=r.batches;const tot=S.q.reduce((a,b)=>a+b.size,0);
  let h=`<div class="card"><b>🐾 Quarantine</b> <span class="muted">— ของที่ย้ายมาพักไว้ รวม ${hs(tot)} ยังไม่คืนพื้นที่จนกว่าจะกด "ล้างถาวร"</span>
  ${r.bases.map(b=>`<div><code>${esc(b)}</code> <a href="#" data-open="${esc(b)}">เปิดโฟลเดอร์</a></div>`).join("")}</div>`;
  if(!S.q.length)h+=`<div class="card muted">ยังไม่มีอะไรใน quarantine</div>`;
  S.q.forEach((b,i)=>{h+=`<details class="card"><summary>📦 ${esc(b.name)} · ${b.count} รายการ · ${hs(b.size)}</summary>
   ${b.items.map(it=>`<div class="f" style="grid-template-columns:1fr auto auto;margin:6px 0"><span><code>${esc(it.orig)}</code><br><span class="muted small">${esc(it.reason)} · ${hs(it.size)}${it.present?"":" · (ไม่พบไฟล์ที่เก็บไว้)"}</span></span>
   <span></span><button class="btn ghost" data-r="${i}:${it.idx}" ${it.present?"":"disabled"}>กู้คืน</button></div>`).join("")}
   <div class="row"><button class="btn mint" data-ra="${i}">กู้คืนทั้งหมด</button><button class="btn danger" data-p="${i}">ล้างถาวร</button></div></details>`});
  $("#view").innerHTML=h;
  const done=async(p,msg)=>{try{const r=await p;if(r.ok===false&&(r.msg||(r.errors||[]).length))toast(r.msg||r.errors[0],1);else{toast(msg(r));await refreshState()}}catch(e){toast(e.message,1)}viewQ()};
  document.querySelectorAll("[data-r]").forEach(b=>b.onclick=()=>{const[i,x]=b.dataset.r.split(":");done(api("/api/q_restore",{bd:S.q[i].bd,idx:+x}),r=>`กู้คืนแล้ว ${r.restored} รายการ ✨`)});
  document.querySelectorAll("[data-ra]").forEach(b=>b.onclick=()=>done(api("/api/q_restore",{bd:S.q[+b.dataset.ra].bd}),r=>`กู้คืนแล้ว ${r.restored} รายการ ✨`));
  document.querySelectorAll("[data-p]").forEach(b=>b.onclick=async()=>{const q=S.q[+b.dataset.p];
    if(await ask({title:"🗑️ ล้างถาวร?",html:`<p>ลบ <b>${esc(q.name)}</b> (${hs(q.size)}) ถาวร <b>กู้คืนไม่ได้</b></p>`,ok:"ล้างถาวร",danger:true,word:"ลบ"}))
      done(api("/api/q_purge",{bd:q.bd}),r=>{confetti();return `ล้างแล้ว ได้พื้นที่คืน ${hs(r.freed)} ✨`})});
  document.querySelectorAll("[data-open]").forEach(a=>a.onclick=async e=>{e.preventDefault();try{await api("/api/open",{path:a.dataset.open})}catch(x){toast(x.message,1)}})}
function viewSet(){const s=S.st.settings;$("#bar").style.display="none";
  $("#view").innerHTML=`<div class="grid2"><div class="card"><h3>📁 โฟลเดอร์โปรเจกต์ที่ให้สแกน</h3><textarea id="sR" rows="4" placeholder="เว้นว่าง = โฟลเดอร์ home ของคุณ (หนึ่งบรรทัดต่อหนึ่งโฟลเดอร์)">${esc(s.roots.join("\n"))}</textarea></div>
  <div class="card"><h3>🗂️ โฟลเดอร์ที่ตรวจไฟล์ซ้ำ</h3><textarea id="sD" rows="4" placeholder="เว้นว่าง = Downloads, Documents, Desktop, Pictures, Videos, Music">${esc(s.dup_roots.join("\n"))}</textarea></div>
  <div class="card"><h3>💻 โฟลเดอร์ VM เพิ่มเติม</h3><textarea id="sV" rows="4" placeholder="ปกติหาเองจาก VMware อยู่แล้ว ใส่เพิ่มถ้ามี VM ที่เก็บที่อื่น">${esc(s.vm_roots.join("\n"))}</textarea></div>
  <div class="card"><h3>📦 ไดรฟ์ที่เก็บ quarantine</h3><select id="sQ"><option value="">ไดรฟ์เดียวกับไฟล์ (ย้ายทันที ไม่กินที่เพิ่ม แต่ยังไม่คืนพื้นที่)</option>
  ${S.st.drives.map(d=>`<option ${s.qdrive===d?"selected":""}>${d}</option>`).join("")}</select>
  <p class="muted small">เลือกไดรฟ์อื่นถ้าอยากให้คืนพื้นที่ไดรฟ์เต็มทันที (ช้ากว่า ต้องมีที่ว่างปลายทาง และจะเช็กให้ก่อนย้าย)</p></div>
  <div class="card"><h3>🌐 เบราว์เซอร์ที่ใช้เปิดแอป</h3><select id="sB"><option value="">อัตโนมัติ (Chrome ก่อน แล้วค่อย Edge)</option><option value="chrome" ${s.browser==="chrome"?"selected":""}>Chrome</option><option value="edge" ${s.browser==="edge"?"selected":""}>Edge</option></select>
  <p class="muted small">มีผลตอนเปิดแอปครั้งต่อไป</p></div></div>
  <div class="row"><button class="btn" id="sSave">💾 บันทึกการตั้งค่า</button></div>
  <div class="card"><h3>🔒 ความเป็นส่วนตัว</h3><p class="small muted">แอปทำงานในเครื่องคุณเท่านั้น (127.0.0.1 พอร์ตสุ่ม + token) ไม่ส่งข้อมูลออกอินเทอร์เน็ต กฎล้างเพิ่มเองได้โดยวางไฟล์ .json ไว้ที่โฟลเดอร์ <code>%LOCALAPPDATA%\\MAR_JFM\\rules</code></p></div>`;
  const lines=id=>$(id).value.split("\n").map(x=>x.trim()).filter(Boolean);
  $("#sSave").onclick=async()=>{try{await api("/api/settings",{roots:lines("#sR"),dup_roots:lines("#sD"),vm_roots:lines("#sV"),qdrive:$("#sQ").value,browser:$("#sB").value});await refreshState();toast("บันทึกแล้ว ✨")}catch(e){toast(e.message,1)}}}
function render(){if(!S.scan){S.tab==="set"||viewHome();return}nav();$("#bar").style.display="none";
  ({clean:viewClean,left:viewLeft,dup:viewDup,info:viewInfo,q:viewQ,set:viewSet})[S.tab]();bar()}
$("#bReport").onclick=async()=>{try{const r=await api("/api/report");toast("บันทึกรายงานที่ Desktop แล้ว 📝");
  if(await ask({title:"📝 บันทึกรายงานแล้ว",html:`<p><code>${esc(r.path)}</code></p><p>เปิดอ่านเลยไหม?</p>`,ok:"เปิดเลย"}))api("/api/open",{path:r.path}).catch(e=>toast(e.message,1))}catch(e){toast(e.message,1)}};
$("#bQuit").onclick=async()=>{if(await ask({title:"ปิดแอป?",html:"<p>ปิดหน้าต่างและหยุดเซิร์ฟเวอร์ในเครื่อง</p>",ok:"ปิดแอป"})){await api("/api/quit").catch(()=>{});document.body.innerHTML="<p style='padding:40px'>ปิดแล้ว บ๊ายบาย 🐱🌈 (ปิดหน้าต่างนี้ได้เลย)</p>"}};
let pingFail=0;
setInterval(()=>api("/api/ping").then(()=>{pingFail=0}).catch(()=>{if(++pingFail>=3&&!document.getElementById("dead")){
  const d=document.createElement("div");d.id="dead";d.style.cssText="position:fixed;inset:0;z-index:99;background:var(--bg);display:flex;align-items:center;justify-content:center;text-align:center;padding:30px";
  d.innerHTML=`<div class="card" style="max-width:460px"><div style="width:200px;margin:0 auto">${RB}</div><h2>แอปหยุดทำงานแล้ว 🐱💤</h2><p class="muted">เซิร์ฟเวอร์ในเครื่องถูกปิดไป (อาจปิดแอป หรือเปิดใหม่แบบ Admin ไปแล้ว) เปิดไฟล์ <b>mar_jfm.pyw</b> ใหม่ได้เลย หน้าต่างนี้ปิดได้</p><button class="btn" onclick="window.close()">ปิดหน้าต่างนี้</button></div>`;
  document.body.appendChild(d)}}),5000);
addEventListener("pagehide",()=>navigator.sendBeacon("/api/bye?t="+TOKEN,"{}"));
(async()=>{try{await refreshState();const r=await api("/api/result");if(r.scan){S.scan=r.scan;$("#bReport").style.display="";preselect();S.tab="clean"}render()}catch(e){document.body.innerHTML="<p style='padding:40px'>เชื่อมต่อแอปไม่ได้ ลองเปิดแอปใหม่อีกครั้งนะ</p>"}})();
</script></body></html>
'''


# ================================================================ เซิร์ฟเวอร์ในเครื่อง (127.0.0.1 พอร์ตสุ่ม + token)
STATE = {"token": "", "port": 0, "scan": None, "findings": {}, "jobs": {}, "last_seen": time.time(), "seen": False,
         "bye": 0.0, "report": None, "busy": False}
JOB_LOCK = threading.Lock()


def quit_app(reason):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(J(DATA_DIR, "exit.log"), "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} pid={os.getpid()} {reason}\n")
    except OSError:
        pass
    os._exit(0)


def new_job(fn):
    jid = secrets.token_hex(4)
    job = {"id": jid, "log": [], "pct": 0, "done": False, "error": None, "result": None}
    STATE["jobs"][jid] = job

    def work():
        global _LOG
        with JOB_LOCK:
            STATE["busy"] = True

            def lg(m):
                job["log"].append(m)
                if m.startswith("[..]"):
                    job["pct"] = min(95, job["pct"] + 6)

            _LOG = lg
            try:
                job["result"] = fn()
            except Exception as e:  # noqa: BLE001
                job["error"] = str(e)
                job["log"].append(traceback.format_exc())
            finally:
                job["pct"], job["done"], STATE["busy"] = 100, True, False
                _LOG = lambda m: None  # noqa: E731

    threading.Thread(target=work, daemon=True).start()
    return jid


def free_now():
    try:
        return shutil.disk_usage(drive_root()).free
    except OSError:
        return 0


def api_state(b):
    drives = []
    if IS_WIN:
        import string
        drives = [f"{c}:" for c in string.ascii_uppercase if os.path.exists(f"{c}:\\")]
    return {"version": VERSION, "admin": is_admin(), "free": free_now(), "drive": drive_root(),
            "settings": SETTINGS, "drives": drives, "has_scan": STATE["scan"] is not None,
            "busy": STATE["busy"], "desktop": get_desktop()}


def api_scan(b):
    if STATE["busy"]:
        return {"error": "กำลังทำงานอื่นอยู่"}
    opts = {"skip_wsl": bool(SETTINGS.get("skip_wsl")), "big_files": bool(SETTINGS.get("big_files")),
            "roots": list(SETTINGS.get("roots", [])), "dup_roots": list(SETTINGS.get("dup_roots", [])),
            "skip_dups": bool(SETTINGS.get("skip_dups"))}

    def task():
        s = run_scan(opts)
        STATE["scan"], STATE["findings"] = s, {f["id"]: f for f in s["findings"]}
        return True

    return {"job": new_job(task)}


def api_job(b):
    job = STATE["jobs"].get(b.get("job", ""))
    if not job:
        return {"error": "ไม่พบงานนี้"}
    since = int(b.get("since", 0))
    return {"log": job["log"][since:], "n": len(job["log"]), "pct": job["pct"], "done": job["done"],
            "error": job["error"], "result": job["result"] if job["done"] else None}


def api_result(b):
    s = STATE["scan"]
    if not s:
        return {"scan": None, "free": free_now()}
    return {"scan": {"time": s["time"], "findings": [public_finding(f) for f in s["findings"]], "ghosts": s["ghosts"],
                     "sections": s["sections"], "vm_roots": s["vm_roots"]}, "free": free_now()}


def api_act(b):
    ids, mode = list(b.get("ids", [])), b.get("mode", "")
    fs = [STATE["findings"][i] for i in ids if i in STATE["findings"] and not STATE["findings"][i]["state"]]
    fs = [f for f in fs if mode in f.get("actions", [])]  # ทำได้เฉพาะรายการที่ผ่านเกณฑ์ (🟡 ไม่ให้ลบ/ย้าย)
    if mode == "delete" and any(f["kind"] in ("leftover", "orphan", "dup") for f in fs) and b.get("confirm") != "ลบ":
        return {"error": "ต้องพิมพ์คำว่า 'ลบ' เพื่อยืนยันการลบจริง"}
    if not fs:
        return {"error": "ไม่มีรายการที่ทำได้"}

    def task():
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        out = {"freed": 0, "moved": 0, "skipped": [], "errors": [], "done": []}
        for f in fs:
            step(f"{'ย้ายเข้า quarantine' if mode == 'quarantine' else 'ลบ'}: {f['title']}")
            r = execute_finding(f, mode, stamp)
            out["freed"] += r["freed"]
            out["moved"] += r["moved"]
            out["skipped"] += r["skipped"]
            out["errors"] += r["errors"]
            ok = (r["freed"] > 0 or r["moved"] > 0) and not r["errors"] and not r["skipped"]
            f["state"] = ("quarantined" if mode == "quarantine" else "deleted") if ok else (
                "partial" if (r["freed"] or r["moved"]) else "")
            out["done"].append({"id": f["id"], "state": f["state"]})
        history_add({"action": mode, "items": [f["title"] for f in fs], "freed": out["freed"], "moved": out["moved"]})
        return out

    return {"job": new_job(task)}


def api_ghosts_remove(b):
    return remove_ghosts([int(i) for i in b.get("idxs", [])])


def api_q_list(b):
    return {"batches": q_list(), "bases": q_bases()}


def api_q_restore(b):
    return q_restore(b.get("bd", ""), b.get("idx"))


def api_q_purge(b):
    return q_purge(b.get("bd", ""))


def api_report(b):
    if not STATE["scan"]:
        return {"error": "ยังไม่ได้สแกน"}
    STATE["report"] = write_report(STATE["scan"], free_now())
    return {"path": STATE["report"]}


def api_open(b):
    p = b.get("path", "")
    allowed = {norm_path(x) for x in q_bases()} | {norm_path(get_desktop()), norm_path(DATA_DIR)}
    if STATE["report"]:
        allowed.add(norm_path(STATE["report"]))
    for f in STATE["findings"].values():
        allowed |= {norm_path(x) for x in f["paths"]}
    for s in (STATE["scan"] or {}).get("ghosts", []):
        allowed.add(norm_path(os.path.dirname(s["vmx"])))
    if not p or norm_path(p) not in allowed or not os.path.exists(p):
        return {"error": "เปิดไม่ได้"}
    if os.path.isfile(p) and not p.lower().endswith(".md"):
        return {"error": "เปิดได้เฉพาะโฟลเดอร์และรายงาน .md"}
    try:
        if hasattr(os, "startfile"):
            os.startfile(p)
        else:
            subprocess.Popen(["xdg-open", p])
    except OSError as e:
        return {"error": str(e)}
    return {"ok": True}


def api_settings(b):
    s = dict(SETTINGS)
    for k in ("roots", "vm_roots", "dup_roots"):
        if isinstance(b.get(k), list):
            s[k] = [str(x).strip() for x in b[k] if str(x).strip()][:20]
    if isinstance(b.get("qdrive"), str) and re.fullmatch(r"([A-Za-z]:)?", b["qdrive"]):
        s["qdrive"] = b["qdrive"].upper()
    if b.get("browser") in ("", "chrome", "edge"):
        s["browser"] = b["browser"]
    for k in ("skip_wsl", "big_files", "skip_dups"):
        if isinstance(b.get(k), bool):
            s[k] = b[k]
    SETTINGS.update(s)
    save_settings(SETTINGS)
    return {"ok": True, "settings": SETTINGS}


def elevate_cmd():
    if getattr(sys, "frozen", False):
        return sys.executable, ""
    exe = sys.executable
    pw = exe[:-10] + "pythonw.exe" if exe.lower().endswith("python.exe") else exe
    if os.path.exists(pw):
        exe = pw
    return exe, f'"{os.path.abspath(__file__)}"'


def api_elevate(b):
    if not IS_WIN:
        return {"error": "ใช้ได้เฉพาะบน Windows"}
    if is_admin():
        return {"ok": True, "already": True}
    exe, params = elevate_cmd()
    r = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
    if r <= 32:
        return {"error": "ไม่ได้เปิดแบบ Admin (อาจกดยกเลิกตอน Windows ถามสิทธิ์)"}
    threading.Timer(1.0, lambda: (close_browser(), quit_app("เปิดใหม่แบบ Admin"))).start()  # ปิดหน้าต่างเก่าให้เอง
    return {"ok": True}


def api_ping(b):
    return {"ok": True}


def api_bye(b):
    STATE["bye"] = time.time()
    return {"ok": True}


def api_quit(b):
    threading.Timer(0.3, lambda: quit_app("ผู้ใช้กดปิดแอป")).start()
    return {"ok": True}


API = {"/api/state": api_state, "/api/scan": api_scan, "/api/job": api_job, "/api/result": api_result,
       "/api/act": api_act, "/api/ghosts_remove": api_ghosts_remove, "/api/q_list": api_q_list,
       "/api/q_restore": api_q_restore, "/api/q_purge": api_q_purge, "/api/report": api_report,
       "/api/open": api_open, "/api/settings": api_settings, "/api/ping": api_ping, "/api/bye": api_bye,
       "/api/quit": api_quit, "/api/elevate": api_elevate}

CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _host_ok(self):
        return self.headers.get("Host", "") in (f"127.0.0.1:{STATE['port']}", f"localhost:{STATE['port']}")

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        for k, v in (("Content-Type", ctype), ("Content-Length", str(len(data))), ("Cache-Control", "no-store"),
                     ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                     ("Content-Security-Policy", CSP)):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/" and self._host_ok() and parse_qs(u.query).get("t", [""])[0] == STATE["token"]:
            STATE["seen"], STATE["last_seen"] = True, time.time()
            return self._send(200, UI_HTML.replace("__TOKEN__", STATE["token"]), "text/html; charset=utf-8")
        self._send(403, json.dumps({"error": "forbidden"}))

    def do_POST(self):
        u = urlparse(self.path)
        tok = self.headers.get("X-Token") or parse_qs(u.query).get("t", [""])[0]
        origin = self.headers.get("Origin")
        ok_origin = origin in (None, f"http://127.0.0.1:{STATE['port']}", f"http://localhost:{STATE['port']}")
        if not (self._host_ok() and ok_origin and secrets.compare_digest(tok or "", STATE["token"])):
            return self._send(403, json.dumps({"error": "forbidden"}))
        fn = API.get(u.path)
        if not fn:
            return self._send(404, json.dumps({"error": "not found"}))
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 1_000_000)
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            STATE["last_seen"] = time.time()
            res = fn(body if isinstance(body, dict) else {})
            self._send(400 if isinstance(res, dict) and res.get("error") and len(res) == 1 else 200,
                       json.dumps(res, ensure_ascii=False, default=str))
        except Exception as e:  # noqa: BLE001
            self._send(500, json.dumps({"error": str(e)}))


class Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def watcher(no_browser):
    start = time.time()
    while True:
        time.sleep(2)
        if no_browser or STATE["busy"]:
            continue
        now = time.time()
        if STATE["bye"] and now - STATE["bye"] > 8 and STATE["last_seen"] < STATE["bye"]:
            quit_app("ปิดหน้าต่างแอปแล้ว")  # ปิดหน้าต่างแล้ว ปิดเซิร์ฟเวอร์ตามเอง
        if not STATE["seen"] and now - start > 120:
            quit_app("ไม่มีหน้าต่างเชื่อมต่อมาภายใน 2 นาที")
        if STATE["seen"] and now - STATE["last_seen"] > 300:
            quit_app("หน้าต่างไม่ส่งสัญญาณมานานกว่า 5 นาที")


# ================================================================ เปิดหน้าต่างแอป (Chrome ก่อน แล้วค่อย Edge)
def find_browser():
    bases = [os.environ.get(k) for k in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData")]
    chrome = [J(b, "Google", "Chrome", "Application", "chrome.exe") for b in bases if b]
    edge = [J(b, "Microsoft", "Edge", "Application", "msedge.exe") for b in bases if b]
    if winreg:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe") as k:
                chrome.append(winreg.QueryValueEx(k, "")[0])
        except OSError:
            pass
    order = edge + chrome if SETTINGS.get("browser") == "edge" else chrome + edge
    return next((p for p in order if p and os.path.exists(p)), None)


BROWSER = {"proc": None, "t": 0.0}


def open_app_window(url):
    exe = find_browser()
    if exe:
        try:  # โปรไฟล์แยกต่อรอบ (ตามเลข PID) เพื่อให้ปิดเฉพาะหน้าต่างของรอบนี้ได้ ไม่ชนกับรอบ Admin ที่เปิดตามมา
            prof = J(DATA_DIR, "profiles", str(os.getpid()))
            BROWSER["proc"] = subprocess.Popen([exe, f"--app={url}", f"--user-data-dir={prof}", "--window-size=1200,860",
                                                "--no-first-run", "--no-default-browser-check"])
            BROWSER["t"] = time.time()
            return
        except OSError:
            pass
    webbrowser.open(url)


def close_browser():
    pr = BROWSER["proc"]
    if pr and pr.poll() is None:
        if IS_WIN:
            run(["taskkill", "/PID", str(pr.pid), "/T", "/F"], 10)
        else:
            pr.terminate()
    if IS_WIN:  # สำรอง: ฆ่าทุกโปรเซสที่ใช้โปรไฟล์ของรอบนี้ (Chrome ที่รันแบบ Admin จะแตกตัวใหม่)
        marker = J(DATA_DIR, "profiles", str(os.getpid())).replace("'", "''")
        run(["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*" + marker + "*' } | "
             "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"], 20)


def cleanup_profiles():
    """ลบโปรไฟล์เบราว์เซอร์ของรอบเก่าที่จบไปแล้ว"""
    if not IS_WIN:
        return
    pdir = J(DATA_DIR, "profiles")
    shutil.rmtree(J(DATA_DIR, "browser-profile"), ignore_errors=True)
    if not os.path.isdir(pdir):
        return
    rc, out = run(["tasklist", "/fo", "csv", "/nh"], 30)
    alive = set()
    for line in out.splitlines():
        parts = [x.strip('"') for x in line.split('","')]
        if len(parts) > 1 and parts[1].isdigit():
            alive.add(parts[1])
    for name in os.listdir(pdir):
        if name not in alive:
            shutil.rmtree(J(pdir, name), ignore_errors=True)


def main():
    args = sys.argv[1:]
    no_browser = "--no-browser" in args
    port = int(args[args.index("--port") + 1]) if "--port" in args else 0
    token = args[args.index("--token") + 1] if "--token" in args else secrets.token_urlsafe(24)
    try:
        srv = Srv(("127.0.0.1", port), Handler)
        STATE.update(token=token, port=srv.server_address[1])
        url = f"http://127.0.0.1:{STATE['port']}/?t={token}"
        threading.Thread(target=watcher, args=(no_browser,), daemon=True).start()
        if no_browser:
            print(url, flush=True)
        else:
            cleanup_profiles()
            open_app_window(url)
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    except Exception:  # noqa: BLE001
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(J(DATA_DIR, "error.log"), "a", encoding="utf-8") as f:
            f.write(traceback.format_exc())
        if IS_WIN:
            ctypes.windll.user32.MessageBoxW(0, f"MAR JFM เปิดไม่ได้ ดูรายละเอียดที่\n{J(DATA_DIR, 'error.log')}",
                                             "MAR JFM", 0x10)


if __name__ == "__main__":
    main()

"""Read-only resources and screenshot retention (no Docker socket)."""
import os
import re
import shutil
import time
from pathlib import Path
from .config import REPORT_DIR
from .profiles import ScopedTarget, active_sources

RETENTION_DAYS=90
RUN=re.compile(r"run_\d+")
PHOTO=re.compile(r"\d+_\d+_try\d+\.png")
STARTED=time.monotonic()

def safe_photo(value,root=None):
    if not value:
        return None
    root=Path(root or REPORT_DIR).resolve()
    p=Path(value)
    try:
        if p.is_symlink() or p.parent.is_symlink() or p.resolve().parent.parent!=root:
            return None
        if not RUN.fullmatch(p.parent.name) or not PHOTO.fullmatch(p.name) or not p.is_file():
            return None
        return p
    except OSError:
        return None

def cleanup_photos(root=None,now=None):
    root=Path(root or REPORT_DIR)
    cutoff=(time.time() if now is None else now)-RETENTION_DAYS*86400
    removed=0
    for p in root.glob("run_*/*.png"):
        p=safe_photo(p,root)
        if p:
            try:
                if p.stat().st_mtime<cutoff:
                    p.unlink()
                    removed+=1
            except OSError:
                pass
    return removed

def keep_error_photo(folder,index,port,result):
    keep=safe_photo(result.screenshot,Path(folder).parent) if result.status not in {"WEB_OK","STOPPED"} else None
    for p in Path(folder).glob(f"{index:04d}_{port}_try*.png"):
        if p!=keep and safe_photo(p,Path(folder).parent):
            try:
                p.unlink()
            except OSError:
                pass
    result.screenshot=str(keep) if keep else ""
    return result

def direct_target(store,pid):
    p=store.profile(pid)
    port=store.quality_reference(pid)
    if not p["enabled"] or port is None:
        raise ValueError("ابتدا کانفیگ را فعال و مرجع DIRECT را ثبت کنید.")
    return ScopedTarget(p["name"]+" [DIRECT]",p["uri"],port,f"v{pid}",p["name"],p["revision"])

def scheduled_scope(store,scope,warnings):
    if scope in {"all","vless","subscription"}:
        return scope
    names=active_sources(store)
    keys=[k for k in dict.fromkeys(scope.split(",")) if k in names]
    if len(keys)!=len(set(scope.split(","))):
        warnings.append("⚠️ منابع حذف یا غیرفعال در زمان‌بندی رد شدند.")
    if not keys:
        raise ValueError("هیچ منبع فعال در زمان‌بندی انتخاب نشده است.")
    return ",".join(keys)

def read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""

def integer(path):
    try:
        return int(read(path))
    except ValueError:
        return None

def cpu_ticks():
    try:
        v=list(map(int,read("/proc/stat").splitlines()[0].split()[1:9]))
        return sum(v),v[3]+v[4]
    except (ValueError,IndexError):
        return None

def net_bytes():
    try:
        rows=[line.split(":") for line in read("/proc/net/dev").splitlines()[2:]]
        vals=[list(map(int,v.split())) for k,v in rows if k.strip()!="lo"]
        return sum(v[0] for v in vals),sum(v[8] for v in vals)
    except (ValueError,IndexError):
        return None

def usage_usec():
    try:
        return int(dict(line.split() for line in read("/sys/fs/cgroup/cpu.stat").splitlines())["usage_usec"])
    except (ValueError,KeyError):
        return None

def mb(n):
    return "N/A" if n is None else f"{n/1024**2:.1f} MiB"

def uptime(seconds):
    if seconds is None:
        return "N/A"
    n=int(seconds)
    return f"{n//86400}d {n//3600%24}h {n//60%60}m"

def bar(p):
    if p is None:
        return "N/A"
    n=max(0,min(10,round(p/10)))
    return ("🟩" if p<70 else "🟨" if p<90 else "🟥")*n+"⬜"*(10-n)+f" {p:.1f}%"

def snapshot(db_path,root=None):
    root=Path(root or REPORT_DIR)
    a,na,ca=cpu_ticks(),net_bytes(),usage_usec()
    start=time.monotonic()
    time.sleep(.25)
    b,nb,cb=cpu_ticks(),net_bytes(),usage_usec()
    elapsed=time.monotonic()-start
    cpu=100*(1-(b[1]-a[1])/(b[0]-a[0])) if a and b and b[0]>a[0] else None
    mem={}
    for line in read("/proc/meminfo").splitlines():
        try:
            k,v=line.split(":",1)
            mem[k]=int(v.split()[0])*1024
        except (ValueError,IndexError):
            pass
    total=mem.get("MemTotal")
    used=total-mem["MemAvailable"] if total and "MemAvailable" in mem else None
    container_cpu=100*(cb-ca)/1e6/elapsed if ca is not None and cb is not None else None
    ram=integer("/sys/fs/cgroup/memory.current")
    limit=integer("/sys/fs/cgroup/memory.max")
    try:
        disk=shutil.disk_usage(Path(db_path).parent)
        disk_text=f"{disk.used/1024**3:.1f} / {disk.total/1024**3:.1f} GiB"
        free=f"{disk.free/1024**3:.1f} GiB"
        disk_bar=bar(100*disk.used/disk.total)
    except OSError:
        disk_text=free=disk_bar="N/A"
    def size(p):
        try:
            return p.stat().st_size
        except OSError:
            return 0
    images=[p for p in root.glob("run_*/*.png") if safe_photo(p,root)]
    db=sum(size(Path(str(db_path)+s)) for s in ("","-wal","-shm"))
    try:
        host_up=float(read("/proc/uptime").split()[0])
    except (ValueError,IndexError):
        host_up=None
    speed=lambda i:f"{max(0,nb[i]-na[i])*8/elapsed/1e6:.2f} Mbps" if na and nb else "N/A"
    cc=f"{container_cpu:.1f}% از یک هسته" if container_cpu is not None else "N/A"
    return (f"🖥 <b>منابع میزبان (نمای /proc)</b>\nCPU · {os.cpu_count() or 1} vCPU\n{bar(cpu)}\n"
            f"RAM: {mb(used)} / {mb(total)}\n{bar(100*used/total if used is not None and total else None)}\nUptime: {uptime(host_up)}\n\n"
            f"🐳 <b>Guardian (کانتینر)</b>\nCPU: {cc}\nRAM: {mb(ram)} / {mb(limit) if limit else 'بدون سقف مشخص'}\n"
            f"⬇ RX: {speed(0)}\n⬆ TX: {speed(1)}\nمدت فعالیت ربات: {uptime(time.monotonic()-STARTED)}\n\n"
            f"💾 <b>فضای ذخیره‌سازی</b>\nDisk: {disk_text}\n{disk_bar}\nفضای آزاد: {free}\n"
            f"SQLite + WAL: {mb(db)}\nتصاویر: {len(images)} فایل · {mb(sum(size(p) for p in images))}\n"
            f"نگهداری تصاویر: {RETENTION_DAYS} روز\nپاک‌سازی خودکار: فعال")

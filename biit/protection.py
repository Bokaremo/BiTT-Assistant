"""Windows folder deletion protection with ACL backups and on-demand elevation."""

from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import secrets
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import config

EVERYONE_SID = "*S-1-1-0"


class ProtectionCommandError(RuntimeError):
    """An icacls failure with a hint about whether elevation can fix it."""

    def __init__(self, message: str, *, retry_as_admin: bool = True):
        super().__init__(message)
        self.retry_as_admin = retry_as_admin


def _store() -> Path:
    path = config.user_dir() / "protection"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _manifest_path() -> Path:
    return _store() / "backups.json"


def _read_manifest() -> list[dict]:
    try:
        data = json.loads(_manifest_path().read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _write_manifest(items: list[dict]) -> None:
    config.save_json(_manifest_path(), items)


def is_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def current_identity() -> str:
    if os.name != "nt":
        return ""
    try:
        return subprocess.check_output(["whoami"], text=True, encoding="mbcs",
                                       errors="replace", stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return f"{os.environ.get('COMPUTERNAME', 'COMPUTER')}\\{os.environ.get('USERNAME', '')}"


def file_system_name(folder: str | Path | None = None) -> str | None:
    """Return the volume file system so unsupported ACL volumes are explained early."""
    if os.name != "nt":
        return None
    try:
        candidate = str(Path(folder).resolve(strict=True)) if folder else str(Path.home())
        volume = ctypes.create_unicode_buffer(32768)
        kernel32 = ctypes.windll.kernel32
        kernel32.GetVolumePathNameW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong]
        kernel32.GetVolumePathNameW.restype = ctypes.c_int
        kernel32.GetVolumeInformationW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_wchar_p, ctypes.c_ulong,
        ]
        kernel32.GetVolumeInformationW.restype = ctypes.c_int
        if not kernel32.GetVolumePathNameW(candidate, volume, len(volume)):
            return None
        fs_name = ctypes.create_unicode_buffer(64)
        if not kernel32.GetVolumeInformationW(volume.value, None, 0, None, None, None,
                                             fs_name, len(fs_name)):
            return None
        return fs_name.value
    except (OSError, TypeError, ValueError):
        return None


def resolve_identity(scope: str, custom: str = "") -> str:
    if scope == "current":
        return current_identity()
    if scope == "everyone":
        return EVERYONE_SID
    identity = " ".join(custom.split())
    if scope != "custom" or not identity or len(identity) > 128:
        raise ValueError("اختر هوية صحيحة أو أدخل اسم الحساب بالنمط DOMAIN\\User.")
    if not re.fullmatch(r"[\w.@$\\-]+(?: [\w.@$\\-]+)*", identity, re.UNICODE):
        raise ValueError("صيغة الحساب المخصص غير صالحة.")
    return identity


def validate_folder(value: str) -> Path:
    if os.name != "nt":
        raise ValueError("حماية المجلدات متاحة على Windows فقط.")
    raw_value = str(value or "").strip().strip('"')
    if not raw_value:
        raise ValueError("اختر المجلد المطلوب من زر «استعراض».")
    try:
        path = Path(raw_value).expanduser().resolve(strict=True)
    except FileNotFoundError as exc:
        raise ValueError("المجلد المحدد غير موجود. أعد اختياره من زر «استعراض»؛ قد يكون المسار محفوظًا بترميز غير صحيح أو تغيّر مكان المجلد.") from exc
    if not path.is_dir():
        raise ValueError("المسار المحدد ليس مجلدًا.")
    if path == Path(path.anchor):
        raise ValueError("اختر مجلدًا داخل القرص، ولا تحدد جذر القرص.")
    protected_roots = [Path(os.environ.get(k, "__missing__")).resolve()
                       for k in ("WINDIR", "ProgramFiles", "ProgramFiles(x86)")
                       if os.environ.get(k)]
    if any(path == root or root in path.parents for root in protected_roots):
        raise ValueError("لا يمكن تطبيق الحماية على مجلدات Windows أو البرامج.")
    fs_name = file_system_name(path)
    if fs_name and fs_name.casefold() not in {"ntfs", "refs"}:
        raise ValueError(f"نظام الملفات {fs_name} لا يدعم صلاحيات حماية Windows المطلوبة. استخدم مجلداً على NTFS أو ReFS.")
    return path


def backups() -> list[dict]:
    return list(reversed(_read_manifest()))


def clear_completed_backups() -> dict:
    """Remove restored backup records without touching active recovery points."""
    items = _read_manifest()
    completed = [item for item in items if item.get("restored") is True]
    if not completed:
        return {"removed_records": 0, "remaining_records": len(items), "cleanup_failures": 0}

    completed_ids = {str(item.get("id") or "") for item in completed}
    remaining = [item for item in items if str(item.get("id") or "") not in completed_ids]
    _write_manifest(remaining)

    backup_root = (_store() / "backups").resolve()
    cleanup_failures = 0
    for item in completed:
        raw_backup = str(item.get("backup_file") or "")
        if not raw_backup:
            continue
        try:
            backup_file = Path(raw_backup).resolve()
            if backup_file.parent != backup_root or not backup_file.name.startswith("acl_"):
                cleanup_failures += 1
                continue
            backup_file.unlink(missing_ok=True)
        except OSError:
            cleanup_failures += 1
    return {"removed_records": len(completed), "remaining_records": len(remaining),
            "cleanup_failures": cleanup_failures}


def _powershell_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


class _ShellExecuteInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong), ("fMask", ctypes.c_ulong),
        ("hwnd", ctypes.c_void_p), ("lpVerb", ctypes.c_wchar_p),
        ("lpFile", ctypes.c_wchar_p), ("lpParameters", ctypes.c_wchar_p),
        ("lpDirectory", ctypes.c_wchar_p), ("nShow", ctypes.c_int),
        ("hInstApp", ctypes.c_void_p), ("lpIDList", ctypes.c_void_p),
        ("lpClass", ctypes.c_wchar_p), ("hkeyClass", ctypes.c_void_p),
        ("dwHotKey", ctypes.c_ulong), ("hIconOrMonitor", ctypes.c_void_p),
        ("hProcess", ctypes.c_void_p),
    ]


def _elevated_run(job: dict) -> dict:
    """Run a one-shot helper using UAC; the main app itself stays unelevated."""
    job_path = _store() / f"job-{secrets.token_hex(8)}.json"
    result_path = job_path.with_suffix(".result.json")
    config.save_json(job_path, {**job, "result_path": str(result_path)})
    if is_admin():
        code = run_helper(str(job_path))
        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            result = {"ok": False, "detail": "لم تُرجع عملية الصلاحيات نتيجة قابلة للقراءة."}
        finally:
            job_path.unlink(missing_ok=True)
            result_path.unlink(missing_ok=True)
        if code or not result.get("ok"):
            raise OSError(result.get("detail") or "فشلت عملية تعديل صلاحيات المجلد.")
        return result
    # A folder owner can often save or change its ACL without elevation. Try
    # that first, which also works on school devices where the signed-in
    # teacher is not an administrator but owns the selected data folder.
    local_code = run_helper(str(job_path))
    try:
        local_result = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        local_result = {"ok": False, "detail": "تعذّر قراءة نتيجة فحص صلاحيات المجلد."}
    if local_code == 0 and local_result.get("ok"):
        job_path.unlink(missing_ok=True)
        result_path.unlink(missing_ok=True)
        return local_result
    local_detail = str(local_result.get("detail") or "تعذّر تعديل صلاحيات المجلد بحساب المستخدم الحالي.")
    result_path.unlink(missing_ok=True)
    if local_result.get("retry_as_admin") is False:
        job_path.unlink(missing_ok=True)
        raise OSError(local_detail)
    if "not recognized" in local_detail.casefold() or "لم يتم التعرف" in local_detail:
        job_path.unlink(missing_ok=True)
        raise OSError(local_detail)
    if getattr(sys, "frozen", False):
        executable = sys.executable
        params = f'--biit-acl-helper "{job_path}"'
        cwd = str(Path(sys.executable).parent)
    else:
        executable = sys.executable
        runner = Path(__file__).resolve().parent.parent / "run.py"
        params = f'"{runner}" --biit-acl-helper "{job_path}"'
        cwd = str(runner.parent)

    info = _ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = 0x00000040  # SEE_MASK_NOCLOSEPROCESS
    info.lpVerb = "runas"
    info.lpFile = executable
    info.lpParameters = params
    info.lpDirectory = cwd
    info.nShow = 0
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_ShellExecuteInfo)]
    shell32.ShellExecuteExW.restype = ctypes.c_bool
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        err = ctypes.get_last_error()
        job_path.unlink(missing_ok=True)
        if result_path.exists():
            result_path.unlink(missing_ok=True)
        if err == 1223:
            raise OSError(err, f"أُلغيت مطالبة صلاحيات المسؤول. فشل التنفيذ بالحساب الحالي: {local_detail}")
        raise OSError(err, f"تعذّر تشغيل مطالبة صلاحيات المسؤول (Windows {err}). فشل التنفيذ بالحساب الحالي: {local_detail}")
    try:
        ctypes.windll.kernel32.WaitForSingleObject(info.hProcess, 0xFFFFFFFF)
        exit_code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(exit_code))
    finally:
        ctypes.windll.kernel32.CloseHandle(info.hProcess)
    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        result = {"ok": False, "detail": "لم تُرجع عملية الصلاحيات نتيجة قابلة للقراءة."}
    finally:
        job_path.unlink(missing_ok=True)
        result_path.unlink(missing_ok=True)
    if exit_code.value or not result.get("ok"):
        detail = str(result.get("detail") or "فشلت عملية تعديل صلاحيات المجلد.")
        denied = any(term in (detail + " " + local_detail).casefold() for term in
                     ("access is denied", "access denied", "تم رفض الوصول"))
        if denied:
            recovery = (" لم تنجح الاستعادة التلقائية؛ احتفظ بنسخة الأذونات من سجل النسخ واطلب مساعدة مسؤول الجهاز."
                        if "تعذّر الرجوع" in detail or "تعذر الرجوع" in detail else
                        " لم تُطبّق الحماية، وأُعيدت الأذونات السابقة إن كان التعديل قد بدأ.")
            raise OSError("رفض Windows تعديل أذونات أحد عناصر المجلد حتى بعد محاولة الصلاحيات الإدارية. "
                          "قد تمنع مزامنة OneDrive أو سياسة الجهاز هذا التغيير. جرّب مجلدًا محليًا على NTFS." + recovery)
        raise OSError(f"{detail} فشل التنفيذ بالحساب الحالي أيضاً: {local_detail}")
    return result


def _run_icacls(args: list[str]) -> str:
    command_args = [*args]
    if "/Q" not in command_args:
        command_args.append("/Q")
    proc = subprocess.run(["icacls", *command_args], capture_output=True, text=True,
                          encoding="mbcs", errors="replace", shell=False)
    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        lowered = output.casefold()
        if any(term in lowered for term in (
            "the system cannot find the path specified",
            "the system cannot find the file specified",
            "the system cannot find the path",
        )):
            raise ProtectionCommandError(
                "تعذّر حفظ الأذونات لأن Windows لم يعثر على أحد الملفات أو المجلدات داخل المسار. "
                "قد يكون عنصر نُقل أو أن ملفًا سحابيًا لم يكتمل تنزيله. لم تُطبّق الحماية؛ "
                "أكمل مزامنة المجلد وتأكد من ثبات محتوياته ثم أعد المحاولة.",
                retry_as_admin=False,
            )
        if "access is denied" in lowered or "access denied" in lowered or "تم رفض الوصول" in output:
            raise ProtectionCommandError(
                "رفض Windows تعديل أذونات أحد عناصر المجلد. سيحاول التطبيق طلب صلاحيات المسؤول.",
                retry_as_admin=True,
            )
        raise ProtectionCommandError(
            "فشل Windows في قراءة أو تعديل أذونات أحد عناصر المجلد. تحقق من صلاحية الحساب ونظام الملفات.",
            retry_as_admin=True,
        )
    return output.strip()


def _apply_deletion_protection(folder: str, identity: str) -> None:
    """Deny deletion without denying SYNCHRONIZE (which prevents opening folders)."""
    script = f"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
try {{
  $folder = {_powershell_quote(folder)}
  $identity = {_powershell_quote(identity)}
  if ($identity.StartsWith('*S-')) {{
    $sid = [System.Security.Principal.SecurityIdentifier]::new($identity.Substring(1))
  }} else {{
    $sid = [System.Security.Principal.NTAccount]::new($identity).Translate([System.Security.Principal.SecurityIdentifier])
  }}
  $acl = [System.IO.Directory]::GetAccessControl($folder)
  $rules = $acl.GetAccessRules($true, $false, [System.Security.Principal.SecurityIdentifier])
  $sync = [int][System.Security.AccessControl.FileSystemRights]::Synchronize
  $delete = [int][System.Security.AccessControl.FileSystemRights]::Delete
  $legacy = @($rules | Where-Object {{
    $_.IdentityReference.Value -eq $sid.Value -and
    $_.AccessControlType -eq [System.Security.AccessControl.AccessControlType]::Deny -and
    (([int]$_.FileSystemRights -band $delete) -ne 0) -and
    (([int]$_.FileSystemRights -band $sync) -ne 0)
  }})
  if ($legacy.Count -gt 0) {{
    throw 'المجلد يحتوي على قاعدة منع قديمة تحجب فتحه. استعد نسخة الأذونات الأصلية من سجل النسخ أولاً.'
  }}
  $rights = [System.Security.AccessControl.FileSystemRights]::Delete -bor [System.Security.AccessControl.FileSystemRights]::DeleteSubdirectoriesAndFiles
  $inheritance = [System.Security.AccessControl.InheritanceFlags]::ContainerInherit -bor [System.Security.AccessControl.InheritanceFlags]::ObjectInherit
  $rule = [System.Security.AccessControl.FileSystemAccessRule]::new($sid, $rights, $inheritance, [System.Security.AccessControl.PropagationFlags]::None, [System.Security.AccessControl.AccessControlType]::Deny)
  $exists = @($rules | Where-Object {{
    $_.IdentityReference.Value -eq $sid.Value -and
    $_.AccessControlType -eq [System.Security.AccessControl.AccessControlType]::Deny -and
    [int]$_.FileSystemRights -eq [int]$rights -and
    $_.InheritanceFlags -eq $inheritance -and
    $_.PropagationFlags -eq [System.Security.AccessControl.PropagationFlags]::None
  }})
  if ($exists.Count -eq 0) {{
    [void]$acl.AddAccessRule($rule)
    [System.IO.Directory]::SetAccessControl($folder, $acl)
  }}
}} catch {{
  [Console]::Error.WriteLine($_.Exception.Message)
  exit 1
}}
"""
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-EncodedCommand", encoded],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), shell=False,
    )
    if proc.returncode:
        detail = (proc.stderr or proc.stdout or "تعذّر تطبيق قاعدة حماية الحذف.").strip()
        retry_as_admin = not any(term in detail.casefold() for term in ("قاعدة منع قديمة", "not recognized"))
        raise ProtectionCommandError(detail, retry_as_admin=retry_as_admin)


def _restore_acls(folder: str | Path, backup_file: str | Path) -> str:
    """Restore an icacls /save file relative to the selected folder's parent."""
    return _run_icacls([str(Path(folder).parent), "/restore", str(backup_file)])


def run_helper(job_path: str) -> int:
    """Entry point called by the elevated copy of the app."""
    result_path: Path | None = None
    job: dict = {}
    backup_ready = False
    try:
        job = json.loads(Path(job_path).read_text(encoding="utf-8"))
        result_path = Path(job["result_path"])
        folder = str(validate_folder(job["folder"]))
        identity = str(job.get("identity") or "")
        operation = job.get("operation")
        if operation in {"backup", "lock"}:
            backup_file = Path(job["backup_file"])
            backup_file.parent.mkdir(parents=True, exist_ok=True)
            _run_icacls([folder, "/save", str(backup_file), "/t"])
            backup_ready = True
            if operation == "lock":
                _apply_deletion_protection(folder, identity)
        elif operation == "restore":
            backup_file = Path(job["backup_file"])
            if not backup_file.is_file():
                raise FileNotFoundError("ملف نسخة الأذونات غير موجود.")
            _restore_acls(folder, backup_file)
        else:
            raise ValueError("عملية صلاحيات غير معروفة.")
        config.save_json(result_path, {"ok": True})
        return 0
    except Exception as exc:  # noqa: BLE001
        recovery_note = ""
        try:
            if job.get("operation") == "lock" and backup_ready:
                _restore_acls(job["folder"], job["backup_file"])
            elif job.get("operation") in {"lock", "backup"}:
                Path(job["backup_file"]).unlink(missing_ok=True)
        except Exception as recovery_error:  # noqa: BLE001
            recovery_note = f" وتعذّر الرجوع للصلاحيات السابقة: {recovery_error}"
        if result_path:
            retry_as_admin = getattr(exc, "retry_as_admin", not isinstance(exc, (FileNotFoundError, ValueError)))
            config.save_json(result_path, {"ok": False, "detail": str(exc) + recovery_note,
                                           "retry_as_admin": retry_as_admin})
        return 1


def _new_backup_record(folder: Path, identity: str, locked: bool) -> dict:
    ident = secrets.token_hex(8)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = _store() / "backups" / f"acl_{stamp}_{ident}.txt"
    record = {"id": ident, "folder": str(folder), "identity": identity,
              "backup_file": str(backup_path), "created_at": datetime.now().isoformat(timespec="seconds"),
              "locked": locked, "restored": False, "status": "جارٍ التنفيذ"}
    items = _read_manifest()
    items.append(record)
    _write_manifest(items)
    try:
        _elevated_run({"operation": "lock" if locked else "backup", "folder": str(folder),
                       "identity": identity, "backup_file": str(backup_path)})
        record["status"] = "جاهز"
    except Exception as exc:
        record["status"] = "تعذّر التطبيق؛ نسخة الاستعادة متاحة" if backup_path.is_file() else "فشل"
        record["error"] = str(exc)
        if not backup_path.is_file():
            items = [item for item in items if item.get("id") != ident]
        _write_manifest(items)
        raise
    _write_manifest(items)
    return record


def create_backup(folder_text: str) -> dict:
    folder = validate_folder(folder_text)
    return _new_backup_record(folder, "", False)


def protect(folder_text: str, scope: str, custom: str = "") -> dict:
    folder = validate_folder(folder_text)
    identity = resolve_identity(scope, custom)
    return _new_backup_record(folder, identity, True)


def restore(backup_id: str) -> dict:
    items = _read_manifest()
    item = next((x for x in items if x.get("id") == backup_id), None)
    if not item:
        raise ValueError("نسخة الأذونات غير موجودة.")
    folder = validate_folder(item["folder"])
    backup_file = Path(item["backup_file"])
    _elevated_run({"operation": "restore", "folder": str(folder),
                   "identity": item.get("identity", ""), "backup_file": str(backup_file)})
    item["restored"] = True
    item["restored_at"] = datetime.now().isoformat(timespec="seconds")
    _write_manifest(items)
    return item


def choose_folder(title: str = "اختر مجلدًا") -> str | None:
    if os.name != "nt":
        return None
    safe_title = title.replace("'", "''")
    script = ("$utf8 = [System.Text.UTF8Encoding]::new($false); "
              "[Console]::OutputEncoding = $utf8; $OutputEncoding = $utf8; "
              "Add-Type -AssemblyName System.Windows.Forms; "
              "$d=New-Object System.Windows.Forms.FolderBrowserDialog; "
              f"$d.Description='{safe_title}'; $d.ShowNewFolderButton=$false; "
              "if($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) "
              "{[Console]::Write($d.SelectedPath)}")
    proc = subprocess.run(["powershell.exe", "-NoProfile", "-STA", "-Command", script],
                          capture_output=True, text=True,
                          encoding="utf-8", errors="strict",
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode:
        raise OSError(proc.stderr.strip() or "تعذّر فتح نافذة اختيار المجلد.")
    return proc.stdout.strip() or None


def choose_output_folder(title: str = "اختر مجلد حفظ الملفات") -> str | None:
    return choose_folder(title)

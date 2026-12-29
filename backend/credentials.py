"""Read a generic credential belonging to the current Windows user."""
import ctypes as ct
import os
import re
from ctypes import wintypes as wt


class Credential(ct.Structure):
    _fields_ = [
        ("Flags", wt.DWORD), ("Type", wt.DWORD), ("TargetName", wt.LPWSTR),
        ("Comment", wt.LPWSTR), ("LastWritten", wt.FILETIME),
        ("CredentialBlobSize", wt.DWORD), ("CredentialBlob", ct.c_void_p),
        ("Persist", wt.DWORD), ("AttributeCount", wt.DWORD),
        ("Attributes", ct.c_void_p), ("TargetAlias", wt.LPWSTR), ("UserName", wt.LPWSTR),
    ]


def qq_secret(app_id):
    if not isinstance(app_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", app_id):
        return ""
    if os.name == "nt":
        try:
            api = ct.WinDLL("Advapi32.dll", use_last_error=True)
            ptr = ct.POINTER(Credential)()
            api.CredReadW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.POINTER(type(ptr))]
            api.CredReadW.restype = wt.BOOL
            api.CredFree.argtypes = [ct.c_void_p]
            api.CredFree.restype = None
            if api.CredReadW("AgentQuotaClock/QQ/" + app_id, 1, 0, ct.byref(ptr)):
                try:
                    item = ptr.contents
                    if item.UserName != app_id or not item.CredentialBlob:
                        return ""
                    raw = ct.string_at(item.CredentialBlob, item.CredentialBlobSize)
                    return raw.decode("utf-16-le").rstrip("\0")
                finally:
                    api.CredFree(ptr)
            if ct.get_last_error() != 1168:  # ERROR_NOT_FOUND
                return ""
        except (OSError, UnicodeError):
            return ""
    if os.environ.get("QQ_APP_ID") == app_id:
        return os.environ.get("QQ_CLIENT_SECRET", "").strip()
    return ""

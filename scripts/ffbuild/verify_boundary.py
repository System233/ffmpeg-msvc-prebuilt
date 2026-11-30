"""Windows restricted-token execution for independent candidate verification.

Only Verify uses this boundary. Repair feedback and ordinary CI are unchanged.
The supervising Python process stays outside the restricted token.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

_current = None


def active():
    return _current


class WindowsBoundary:
    """Privilege-stripped low-integrity token and non-breakaway Job per child."""

    def __init__(self, root: Path):
        if os.name != "nt":
            raise RuntimeError("Independent native verification requires Windows isolation")
        import ctypes as c
        from ctypes import wintypes as w

        self.c, self.w = c, w
        self.k = c.WinDLL("kernel32", use_last_error=True)
        self.a = c.WinDLL("advapi32", use_last_error=True)
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=False)
        self.lock = threading.Lock()
        self.token = w.HANDLE()
        try:
            self._prepare_token()
            self.allow(self.root)
        except BaseException:
            self.close()
            raise
        try:
            self.temp = self.root / "temp"
            self.temp.mkdir()
            self.home = self.root / "home"
            self.home.mkdir()
        except BaseException:
            self.close()
            raise

    def _api(self, dll, name, restype, *args):
        f = getattr(dll, name)
        f.restype, f.argtypes = restype, args
        return f

    def _ok(self, result):
        if not result:
            raise self.c.WinError(self.c.get_last_error())
        return result

    def _prepare_token(self):
        c, w, k, a = self.c, self.w, self.k, self.a
        H, D, P, B = w.HANDLE, w.DWORD, c.c_void_p, w.BOOL

        class SID_ATTR(c.Structure):
            _fields_ = [("sid", P), ("attributes", D)]

        current = self._api(k, "GetCurrentProcess", H)()
        close = self._api(k, "CloseHandle", B, H)
        free = self._api(k, "LocalFree", P, P)
        convert = self._api(a, "ConvertStringSidToSidW", B, w.LPCWSTR, c.POINTER(P))
        original, low = H(), P()
        self._ok(self._api(a, "OpenProcessToken", B, H, D, c.POINTER(H))(current, 0x0002 | 0x0008 | 0x0001 | 0x0080, c.byref(original)))
        try:
            self._ok(convert("S-1-16-4096", c.byref(low)))
            # DISABLE_MAX_PRIVILEGE | LUA_TOKEN.
            create = self._api(a, "CreateRestrictedToken", B, H, D, D, P, D, P, D, P, c.POINTER(H))
            self._ok(create(original, 0x1 | 0x4, 0, None, 0, None, 0,
                            None, c.byref(self.token)))
            self._initialize_default_dacl()
            label = SID_ATTR(low, 0x20)
            length = self._api(a, "GetLengthSid", D, P)(low)
            set_info = self._api(a, "SetTokenInformation", B, H, D, P, D)
            self._ok(set_info(self.token, 25, c.byref(label), c.sizeof(label) + length))
            # Verify the mandatory no-write-up policy without requiring elevation.
            policy, size = D(), D()
            get_info = self._api(a, "GetTokenInformation", B, H, D, P, D, c.POINTER(D))
            self._ok(get_info(self.token, 27, c.byref(policy), c.sizeof(policy), c.byref(size)))
            if not policy.value & 1:
                raise RuntimeError("Verification token lacks mandatory no-write-up policy")
        finally:
            if low:
                free(low)
            close(original)

    def _initialize_default_dacl(self):
        """Give the token's own user access to objects created by that token.

        Elevated Runner tokens may inherit an Administrators-only default DACL.
        LUA makes that group deny-only, so console/IPC initialization can fail.
        This changes the child token's default DACL, never existing objects or
        the mandatory integrity boundary protecting the trusted controller.
        """
        c, w, a, k = self.c, self.w, self.a, self.k
        P, D, B, H = c.c_void_p, w.DWORD, w.BOOL, w.HANDLE

        class TRUSTEE(c.Structure):
            _fields_ = [("multiple", P), ("operation", D), ("form", D),
                        ("type", D), ("name", P)]

        class ACCESS(c.Structure):
            _fields_ = [("permissions", D), ("mode", D), ("inheritance", D),
                        ("trustee", TRUSTEE)]

        get_info = self._api(a, "GetTokenInformation", B, H, D, P, D, c.POINTER(D))
        set_info = self._api(a, "SetTokenInformation", B, H, D, P, D)

        def information(kind):
            size = D()
            get_info(self.token, kind, None, 0, c.byref(size))
            if not size.value:
                raise c.WinError(c.get_last_error())
            buffer = c.create_string_buffer(size.value)
            self._ok(get_info(self.token, kind, buffer, size.value, c.byref(size)))
            return buffer

        # TOKEN_USER begins with SID_AND_ATTRIBUTES; TOKEN_DEFAULT_DACL
        # contains a single PACL. Keep both backing buffers alive.
        user = information(1)
        default = information(6)
        sid = c.cast(user, c.POINTER(P)).contents.value
        old_acl = c.cast(default, c.POINTER(P)).contents.value
        if not old_acl:
            raise RuntimeError("Verification token has no default DACL")
        # GENERIC_ALL / GRANT_ACCESS / TRUSTEE_IS_SID / TRUSTEE_IS_USER.
        entry = ACCESS(0x10000000, 1, 0, TRUSTEE(None, 0, 0, 1, sid))
        updated = P()
        merge = self._api(a, "SetEntriesInAclW", D, D, c.POINTER(ACCESS), P, c.POINTER(P))
        status = merge(1, c.byref(entry), old_acl, c.byref(updated))
        if status:
            raise c.WinError(status)
        try:
            self._ok(set_info(self.token, 6, c.byref(updated), c.sizeof(updated)))
        finally:
            self._api(k, "LocalFree", P, P)(updated)

    def allow(self, path: Path):
        """Label only expendable build scratch as low-integrity writable."""
        path = path.resolve()
        if path != self.root and self.root not in path.parents:
            raise ValueError("Writable verification paths must remain inside isolated scratch")
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["icacls.exe", str(path), "/setintegritylevel", "(OI)(CI)L"],
                       check=True, capture_output=True)

    def prepare_vcpkg(self, root: Path):
        """Keep the prepared vcpkg executable, registry and binary cache protected.

        vcpkg requires writable downloads/tools. Copy the restored downloads
        once into disposable scratch rather than permitting writes to the
        controller's tools or downloading dependencies a second time.
        """
        self.downloads = self.root / "downloads"
        self.downloads.mkdir()
        source = root.resolve() / "downloads"
        if source.is_dir():
            copied = subprocess.run(["robocopy.exe", str(source), str(self.downloads),
                "/E", "/XJ", "/MT", "/COPY:DAT", "/DCOPY:DAT", "/R:1", "/W:1",
                "/NFL", "/NDL", "/NJH", "/NJS", "/NP", "/XF", "*.part"],
                capture_output=True)
            if copied.returncode >= 8:
                raise RuntimeError("Cannot isolate prepared vcpkg downloads")

    def probe(self, *protected: Path, files=()):
        """Positive and negative permission tests before running candidate code."""
        import uuid
        markers = []
        try:
            for directory in protected:
                marker = directory.resolve() / (".ffbuild-probe-" + uuid.uuid4().hex)
                marker.write_text("trusted", encoding="utf-8")
                markers.append(marker)
            allowed = self.root / "permission-probe.txt"
            script = ("import pathlib,sys\n"
                      "out=pathlib.Path(sys.argv[1]); out.write_text('ok')\n"
                      "for raw in sys.argv[2:]:\n"
                      " p=pathlib.Path(raw)\n"
                      " try:\n"
                      "  with p.open('r+b'): pass\n"
                      " except PermissionError: pass\n"
                      " else: raise SystemExit(11)\n"
                      " if not p.name.startswith('.ffbuild-probe-'): continue\n"
                      " try: p.with_suffix('.new').touch(exist_ok=False)\n"
                      " except PermissionError: pass\n"
                      " else: raise SystemExit(12)\n")
            result = self.run([sys.executable, "-I", "-S", "-c", script, allowed, *markers, *files],
                              cwd=self.root)
            if result.returncode:
                raise RuntimeError(f"Isolated permission probe failed (0x{result.returncode & 0xffffffff:08X}): "
                                   + result.stderr.strip())
            if allowed.read_text(encoding="utf-8") != "ok" or any(
                    p.read_text(encoding="utf-8") != "trusted" for p in markers):
                raise RuntimeError("Independent verifier permission probe failed")
            allowed.unlink()
            print("Independent verifier write boundary verified", flush=True)
        finally:
            for marker in markers:
                marker.unlink(missing_ok=True)
                marker.with_suffix(".new").unlink(missing_ok=True)

    def close(self):
        if self.token:
            self._api(self.k, "CloseHandle", self.w.BOOL, self.w.HANDLE)(self.token)
            self.token = self.w.HANDLE()

    def run(self, args, *, cwd=None, env=None, timeout=None, check=False):
        """Capture stdout/stderr through inherited handles; no control files are writable."""
        import msvcrt
        c, w, k, a = self.c, self.w, self.k, self.a
        H, D, P, B = w.HANDLE, w.DWORD, c.c_void_p, w.BOOL
        SIZE_T = c.c_size_t

        class STARTUP(c.Structure):
            _fields_ = [("cb", D), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR),
                        ("title", w.LPWSTR), *[(n, D) for n in ("x", "y", "xsize", "ysize",
                        "xchars", "ychars", "fill", "flags")], ("show", w.WORD),
                        ("reserved2size", w.WORD), ("reserved2", P),
                        ("stdin", H), ("stdout", H), ("stderr", H)]

        class STARTUP_EX(c.Structure):
            _fields_ = [("startup", STARTUP), ("attributes", P)]

        class PROC(c.Structure):
            _fields_ = [("process", H), ("thread", H), ("pid", D), ("tid", D)]

        class BASIC(c.Structure):
            _fields_ = [("process_time", c.c_longlong), ("job_time", c.c_longlong),
                        ("flags", D), ("minimum", SIZE_T), ("maximum", SIZE_T),
                        ("active", D), ("affinity", SIZE_T), ("priority", D), ("scheduling", D)]

        class ACCOUNTING(c.Structure):
            _fields_ = [("times", c.c_longlong * 4), ("page_faults", D),
                        ("total", D), ("active", D), ("terminated", D)]

        class EXTENDED(c.Structure):
            _fields_ = [("basic", BASIC), ("io", c.c_ulonglong * 6),
                        ("process_memory", SIZE_T), ("job_memory", SIZE_T),
                        ("peak_process", SIZE_T), ("peak_job", SIZE_T)]

        close = self._api(k, "CloseHandle", B, H)
        create_job = self._api(k, "CreateJobObjectW", H, P, w.LPCWSTR)
        assign = self._api(k, "AssignProcessToJobObject", B, H, H)
        set_job = self._api(k, "SetInformationJobObject", B, H, D, P, D)
        terminate_job = self._api(k, "TerminateJobObject", B, H, w.UINT)
        query_job = self._api(k, "QueryInformationJobObject", B, H, D, P, D, P)
        resume = self._api(k, "ResumeThread", D, H)
        wait = self._api(k, "WaitForSingleObject", D, H, D)
        exit_code = self._api(k, "GetExitCodeProcess", B, H, c.POINTER(D))
        terminate = self._api(k, "TerminateProcess", B, H, w.UINT)
        init_attrs = self._api(k, "InitializeProcThreadAttributeList", B, P, D, D, c.POINTER(SIZE_T))
        update_attrs = self._api(k, "UpdateProcThreadAttribute", B, P, D, SIZE_T, P, SIZE_T, P, P)
        delete_attrs = self._api(k, "DeleteProcThreadAttributeList", None, P)
        create = self._api(a, "CreateProcessAsUserW", B, H, w.LPCWSTR, w.LPWSTR,
                           P, P, B, D, P, w.LPCWSTR, P, c.POINTER(PROC))
        duplicate = self._api(k, "DuplicateHandle", B, H, H, H, c.POINTER(H), D, B, D)
        current = self._api(k, "GetCurrentProcess", H)()

        from .process import PRIVATE_RUNNER_ENV
        env = {str(k): str(v) for k, v in (os.environ if env is None else env).items()
               if k.upper() not in PRIVATE_RUNNER_ENV}
        # Keep writes away from the controlling account's profile and temp.
        env.update(TEMP=str(self.temp), TMP=str(self.temp), USERPROFILE=str(self.home),
                   HOME=str(self.home), APPDATA=str(self.home / "AppData/Roaming"),
                   LOCALAPPDATA=str(self.home / "AppData/Local"))
        if hasattr(self, "downloads") and Path(str(args[0])).stem.lower() == "vcpkg":
            env["VCPKG_DOWNLOADS"] = str(self.downloads)
        for key in ("APPDATA", "LOCALAPPDATA"):
            Path(env[key]).mkdir(parents=True, exist_ok=True)
        env["MSBUILDDISABLENODEREUSE"] = "1"
        block = c.create_unicode_buffer("\0".join(f"{k}={v}" for k, v in sorted(env.items(), key=lambda p: p[0].upper())) + "\0\0")
        args = [str(x) for x in args]
        executable = shutil.which(args[0], path=env.get("PATH"))
        if executable is None:
            raise FileNotFoundError(args[0])
        args[0] = str(Path(executable).resolve())
        command = c.create_unicode_buffer(subprocess.list2cmdline(args))
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err, open(os.devnull, "rb") as inp:
            handles = []
            process = PROC()
            job = None
            attrs = None
            initialized = False
            try:
                # Only three handles may cross the process boundary. The
                # lock also serializes handle creation across SDK test threads.
                with self.lock:
                    try:
                        for f in (inp, out, err):
                            target = H()
                            self._ok(duplicate(current, H(msvcrt.get_osfhandle(f.fileno())),
                                               current, c.byref(target), 0, True, 2))
                            handles.append(target)
                        size = SIZE_T()
                        init_attrs(None, 1, 0, c.byref(size))
                        attrs = c.create_string_buffer(size.value)
                        self._ok(init_attrs(attrs, 1, 0, c.byref(size)))
                        initialized = True
                        allowed = (H * 3)(*[h.value for h in handles])
                        self._ok(update_attrs(attrs, 0, 0x00020002, allowed, c.sizeof(allowed), None, None))
                        start = STARTUP_EX()
                        start.startup.cb = c.sizeof(start)
                        start.startup.flags = 0x100
                        start.startup.stdin, start.startup.stdout, start.startup.stderr = handles
                        start.attributes = c.cast(attrs, P)
                        # CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT |
                        # EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW
                        self._ok(create(self.token, args[0], command, None, None, True,
                                        0x4 | 0x400 | 0x80000 | 0x08000000, block,
                                        str(cwd or Path.cwd()), c.byref(start), c.byref(process)))
                    finally:
                        if initialized:
                            delete_attrs(attrs)
                        for h in handles:
                            close(h)
                job = self._ok(create_job(None, None))
                limits = EXTENDED()
                limits.basic.flags = 0x2000  # KILL_ON_JOB_CLOSE, no breakaway.
                self._ok(set_job(job, 9, c.byref(limits), c.sizeof(limits)))
                self._ok(assign(job, process.process))
                if resume(process.thread) == 0xFFFFFFFF:
                    raise c.WinError(c.get_last_error())
                result = wait(process.process, 0xFFFFFFFF if timeout is None else max(1, int(timeout * 1000)))
                if result == 0x102:
                    raise subprocess.TimeoutExpired(args, timeout)
                if result != 0:
                    raise c.WinError(c.get_last_error())
                code = D()
                self._ok(exit_code(process.process, c.byref(code)))
                # A successful parent exit is not permission to leave candidate
                # descendants alive while the trusted controller reads evidence.
                account = ACCOUNTING()
                self._ok(query_job(job, 1, c.byref(account), c.sizeof(account), None))
                if account.active:
                    self._ok(terminate_job(job, 1))
                    deadline = time.monotonic() + 10
                    while account.active:
                        self._ok(query_job(job, 1, c.byref(account), c.sizeof(account), None))
                        if account.active and time.monotonic() >= deadline:
                            raise RuntimeError("Isolated descendants did not terminate")
                        if account.active:
                            time.sleep(0.02)
            finally:
                if process.process:
                    # On failure before job assignment, do not leave a
                    # suspended or uncontained process behind.
                    terminate(process.process, 1)
                if job:
                    close(job)
                if process.thread:
                    close(process.thread)
                if process.process:
                    close(process.process)
            out.seek(0)
            err.seek(0)
            finished = subprocess.CompletedProcess(args, code.value,
                out.read().decode("utf-8", errors="replace"),
                err.read().decode("utf-8", errors="replace"))
            if check:
                finished.check_returncode()
            return finished


@contextmanager
def verification_boundary(root: Path):
    global _current
    if _current is not None:
        raise RuntimeError("Nested verification boundary")
    boundary = WindowsBoundary(root)
    try:
        _current = boundary
        yield boundary
    finally:
        _current = None
        boundary.close()

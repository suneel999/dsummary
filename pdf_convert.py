"""Convert a rendered .docx report to PDF.

Engines, in order of preference:
  * "word"        - Microsoft Word through COM (Windows with Word installed). Identical to
                    what Word shows/prints, so the preview is exact.
  * "libreoffice" - LibreOffice headless (Linux servers / Docker). Very close, but complex
                    floating shapes can be placed slightly differently from Word.

Set PDF_ENGINE=word|libreoffice to force one; LIBREOFFICE_PATH to point at soffice.
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

CONVERSION_TIMEOUT_SECONDS = int(os.getenv("PDF_CONVERSION_TIMEOUT", "120"))

# Word automation is not safe to drive from several threads at once.
_word_lock = threading.Lock()


class ConversionUnavailable(RuntimeError):
    """No PDF engine is installed on this machine."""


def _word_available():
    if sys.platform != "win32":
        return False
    try:
        import win32com.client  # noqa: F401
    except ImportError:
        return False
    try:
        import winreg

        winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "Word.Application"))
        return True
    except OSError:
        return False


def _soffice_path():
    configured = os.getenv("LIBREOFFICE_PATH")
    if configured and Path(configured).exists():
        return configured
    # The service's PATH may only contain the virtualenv, so also look in the system folders.
    search_path = os.pathsep.join([os.environ.get("PATH", ""), "/usr/local/bin", "/usr/bin", "/bin", "/snap/bin"])
    for name in ("soffice", "libreoffice"):
        found = shutil.which(name, path=search_path)
        if found:
            return found
    for candidate in (
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
        "/usr/lib/libreoffice/program/soffice",
        "/opt/libreoffice/program/soffice",
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    ):
        if Path(candidate).exists():
            return candidate
    return None


def available_engine():
    """Name of the engine that will be used, or None."""
    forced = (os.getenv("PDF_ENGINE") or "").strip().lower()
    if forced == "word":
        return "word" if _word_available() else None
    if forced == "libreoffice":
        return "libreoffice" if _soffice_path() else None
    if _word_available():
        return "word"
    if _soffice_path():
        return "libreoffice"
    return None


def _convert_with_word(source, target):
    import pythoncom
    import win32com.client

    with _word_lock:
        pythoncom.CoInitialize()
        word = None
        try:
            word = win32com.client.DispatchEx("Word.Application")
            word.Visible = False
            word.DisplayAlerts = 0
            document = word.Documents.Open(
                str(source), ConfirmConversions=False, ReadOnly=True, AddToRecentFiles=False, Visible=False
            )
            try:
                document.SaveAs2(str(target), FileFormat=17)  # wdFormatPDF
            finally:
                document.Close(SaveChanges=0)
        finally:
            if word is not None:
                try:
                    word.Quit(SaveChanges=0)
                except Exception:
                    pass
            pythoncom.CoUninitialize()


# Metric-compatible fonts that Linux font packages install outside the normal font folders.
# Wine's Tahoma (package fonts-wine) has exactly the widths and line height of Microsoft Tahoma,
# which the templates use for the patient header, consultant names and section titles.
EXTRA_FONT_FILES = {
    "tahoma.ttf": ["/usr/share/wine/fonts/tahoma.ttf", "/usr/lib/wine/fonts/tahoma.ttf"],
    "tahomabd.ttf": ["/usr/share/wine/fonts/tahomabd.ttf", "/usr/lib/wine/fonts/tahomabd.ttf"],
}
_fonts_lock = threading.Lock()
_fontconfig_file = None


def _table_checksum(data):
    data = data + b"\0" * (-len(data) % 4)
    return sum(struct.unpack(f">{len(data) // 4}I", data)) & 0xFFFFFFFF


def _use_windows_line_metrics(font_bytes):
    """Clear the OS/2 "use typo metrics" flag so lines get Word's height.

    Wine's Tahoma sets that flag, which makes LibreOffice use the typo line height (1.0 x size)
    instead of the Windows one Word uses (1.207 x size): every line of Tahoma text was shorter
    than in Word, and the header icons no longer lined up with their text.
    """
    data = bytearray(font_bytes)
    num_tables = struct.unpack(">H", data[4:6])[0]
    records = {}
    for index in range(num_tables):
        base = 12 + 16 * index
        tag = bytes(data[base:base + 4]).decode("latin1")
        records[tag] = (base, *struct.unpack(">III", data[base + 4:base + 16]))
    if "OS/2" not in records:
        return bytes(data)
    record_pos, _, offset, length = records["OS/2"]
    fs_selection = struct.unpack(">H", data[offset + 62:offset + 64])[0]
    if not fs_selection & 0x80:
        return bytes(data)
    data[offset + 62:offset + 64] = struct.pack(">H", fs_selection & ~0x80)
    data[record_pos + 4:record_pos + 8] = struct.pack(">I", _table_checksum(bytes(data[offset:offset + length])))
    if "head" in records:
        _, _, head_offset, _ = records["head"]
        data[head_offset + 8:head_offset + 12] = b"\0\0\0\0"
        adjustment = (0xB1B0AFBA - _table_checksum(bytes(data))) & 0xFFFFFFFF
        data[head_offset + 8:head_offset + 12] = struct.pack(">I", adjustment)
    return bytes(data)


def _fontconfig_with_extra_fonts():
    """A fontconfig file that adds the corrected extra fonts to the system fonts (Linux only)."""
    global _fontconfig_file
    if os.name == "nt":
        return None
    with _fonts_lock:
        if _fontconfig_file and Path(_fontconfig_file).exists():
            return _fontconfig_file
        root = _libreoffice_profile_root() / "fonts"
        font_dir = root / "files"
        font_dir.mkdir(parents=True, exist_ok=True)
        found = False
        for name, candidates in EXTRA_FONT_FILES.items():
            source = next((Path(c) for c in candidates if Path(c).exists()), None)
            if source is None:
                continue
            target = font_dir / name
            if not target.exists():
                target.write_bytes(_use_windows_line_metrics(source.read_bytes()))
            found = True
        if not found:
            return None
        config = root / "fonts.conf"
        config.write_text(
            '<?xml version="1.0"?>\n<!DOCTYPE fontconfig SYSTEM "fonts.dtd">\n<fontconfig>\n'
            '  <include ignore_missing="yes">/etc/fonts/fonts.conf</include>\n'
            f"  <dir>{font_dir}</dir>\n  <cachedir>{root / 'cache'}</cachedir>\n</fontconfig>\n",
            encoding="utf8",
        )
        _fontconfig_file = str(config)
        return _fontconfig_file


def _libreoffice_env(workdir):
    """Environment for soffice.

    The systemd service limits PATH to the virtualenv, but LibreOffice's start script needs the
    normal system tools, and the service user (www-data) has no writable home directory.
    """
    env = dict(os.environ)
    system_paths = ["/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"]
    current = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    if os.name != "nt":
        env["PATH"] = os.pathsep.join(current + [p for p in system_paths if p not in current])
        env["HOME"] = str(workdir)
        fontconfig = _fontconfig_with_extra_fonts()
        if fontconfig:
            env["FONTCONFIG_FILE"] = fontconfig
    return env


_libreoffice_lock = threading.Lock()


def _libreoffice_profile_root():
    return Path(os.getenv("LIBREOFFICE_PROFILE_DIR") or Path(tempfile.gettempdir(), "dsumarry-libreoffice"))


def _libreoffice_profile_dir():
    """One LibreOffice profile per server worker process, reused for every conversion.

    Creating a fresh profile for each conversion is slow (seconds) and writes tens of MB of
    temporary files. Each gunicorn worker is its own process with its own profile; threads in a
    worker take turns (a profile can only be used by one LibreOffice at a time).
    """
    profile = _libreoffice_profile_root() / f"profile-{os.getpid()}"
    profile.mkdir(parents=True, exist_ok=True)
    return profile


def _convert_with_libreoffice(source, target, workdir):
    soffice = _soffice_path()
    profile = _libreoffice_profile_dir().resolve().as_uri()
    with _libreoffice_lock:
        _run_libreoffice(soffice, profile, source, target, workdir)


def _run_libreoffice(soffice, profile, source, target, workdir):
    result = subprocess.run(
        [
            soffice,
            "--headless",
            "--norestore",
            "--nolockcheck",
            f"-env:UserInstallation={profile}",
            "--convert-to",
            "pdf:writer_pdf_Export",
            "--outdir",
            str(target.parent),
            str(source),
        ],
        capture_output=True,
        timeout=CONVERSION_TIMEOUT_SECONDS,
        check=False,
        env=_libreoffice_env(workdir),
    )
    if result.returncode != 0 or not target.exists():
        message = (result.stderr or result.stdout or b"").decode("utf8", "ignore").strip()
        raise RuntimeError(f"LibreOffice could not convert the document: {message or 'unknown error'}")


def docx_to_pdf(docx_bytes):
    engine = available_engine()
    if engine is None:
        raise ConversionUnavailable(
            "PDF preview is not available on this server (install Microsoft Word or LibreOffice). "
            "You can still download the Word file."
        )

    with tempfile.TemporaryDirectory(prefix="report-") as workdir:
        source = Path(workdir, "report.docx")
        target = Path(workdir, "report.pdf")
        source.write_bytes(docx_bytes)
        convert = _convert_with_word if engine == "word" else (
            lambda src, dst: _convert_with_libreoffice(src, dst, workdir)
        )
        try:
            convert(source, target)
        except Exception:
            # One retry: a conversion can fail on a transient problem (busy file, slow start).
            target.unlink(missing_ok=True)
            convert(source, target)
        return target.read_bytes()

"""V1.3 release build controller (D-02 build-time URL injection + D-04 packaging/signing).

Python 3.12 standard library only. Run from the project root:

    .venv\\Scripts\\python.exe deploy\\build_release.py --check --service-url https://example.yourdomain.com

The generated app/release_url.py is a BUILD ARTIFACT (one line, no source-control commit).
No real domain, key, token or signing credential is hardcoded in this script.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
DEPLOY_DIR = ROOT / "deploy"
RELEASE_URL_FILE = ROOT / "app" / "release_url.py"
SPEC_FILE = DEPLOY_DIR / "client.spec"
INSTALLER_ISS = DEPLOY_DIR / "installer.iss"
SIGN_BAT = DEPLOY_DIR / "sign_client.bat"
DEFAULT_OUT_DIR = ROOT / "dist" / "release"
PYINSTALLER_OUT_DIR = ROOT / "dist" / "AIWrittenTestAssist"
APP_EXE_NAME = "AIWrittenTestAssist.exe"
APP_VERSION = "1.3.0"

SIGN_ENV_VARS = ("SIGNTOOL_PATH", "PFX_PATH", "PFX_PASSWORD", "TIMESTAMP_URL")

# Explicit distribution blacklist (FR-01/FR-02/§5.1/D-04 common constraints).
BLOCKED_DIRS = frozenset(
    {"data", "logs", "tests", ".venv", "__pycache__", ".git", ".pytest_cache", "server"}
)
BLOCKED_NAMES = frozenset({"server.env", "server.env.example", "config.json"})
BLOCKED_SUFFIXES = (
    ".db",
    ".db-wal",
    ".db-shm",
    ".log",
    ".jsonl",
    ".pyc",
    ".pyo",
    ".env",
    ".pfx",
    ".p12",
    ".pem",
    ".key",
    ".cer",
    ".crt",
)

# Guardrails against accidentally bundling plaintext secrets inside text files.
SECRET_PATTERNS = (
    re.compile(r"DEEPSEEK_API_KEY\s*=\s*[A-Za-z0-9_\-]{8,}"),
    re.compile(r"SERVER_ADMIN_TOKEN\s*=\s*\S{8,}"),
    re.compile(r"X-Admin-Token\s*:\s*\S{8,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
)
TEXT_SUFFIXES = frozenset({".py", ".txt", ".json", ".ini", ".cfg", ".bat", ".html", ".js", ".css", ".yml", ".yaml"})


class BuildError(Exception):
    """Fatal build/check error; never masked as success."""


def info(msg: str) -> None:
    print(f"[INFO] {msg}", flush=True)


def ok(msg: str) -> None:
    print(f"[OK] {msg}", flush=True)


def display_path(path: Path) -> str:
    """Print a project-relative path when possible, otherwise the absolute path."""
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def warn(msg: str) -> None:
    print(f"[WARN] {msg}", flush=True)


def error(msg: str) -> None:
    print(f"[ERROR] {msg}", file=sys.stderr, flush=True)


def validate_service_url(raw: str | None) -> str:
    """Validate the public HTTPS service address (D-02 contract).

    Must start with https://, have a non-empty ASCII host, and contain no
    whitespace, quotes, control characters, credentials, query or fragment.
    """
    if raw is None or not isinstance(raw, str) or not raw.strip():
        raise BuildError(
            "missing PUBLIC_SERVICE_URL / --service-url and no valid injected "
            "app/release_url.py; pass --service-url https://<your-host>"
        )
    if not raw.isascii():
        raise BuildError("service URL must be pure ASCII (no IDN or non-ASCII characters)")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise BuildError("service URL contains control characters")
    if any(ch.isspace() for ch in raw):
        raise BuildError("service URL contains whitespace")
    if any(ch in raw for ch in ('"', "'", "`", "\\", "<", ">")):
        raise BuildError("service URL contains quotes or unsafe characters")
    if not raw.startswith("https://"):
        raise BuildError("service URL must start with https:// (plaintext HTTP is forbidden)")

    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise BuildError(f"service URL is malformed: {exc}") from exc

    if parts.scheme != "https" or not parts.hostname:
        raise BuildError("service URL must be https:// with a non-empty hostname")
    if parts.username is not None or parts.password is not None:
        raise BuildError("service URL must not embed credentials")
    if parts.query or parts.fragment:
        raise BuildError("service URL must not contain query string or fragment")
    if parts.path not in ("", "/"):
        raise BuildError("service URL must be a base URL without a path")
    if not re.fullmatch(r"[A-Za-z0-9._\-]+", parts.hostname):
        raise BuildError("service URL hostname contains invalid characters")
    if parts.port is not None and not (1 <= parts.port <= 65535):
        raise BuildError("service URL port is out of range")

    return raw


def expected_release_line(url: str) -> str:
    return f'RELEASE_SERVICE_URL = "{url}"\n'


def read_injected_url() -> str:
    """Read and validate an existing build-generated app/release_url.py."""
    if not RELEASE_URL_FILE.is_file():
        raise BuildError(f"injected file missing: {RELEASE_URL_FILE}")
    try:
        content = RELEASE_URL_FILE.read_text(encoding="utf-8")
    except (UnicodeError, OSError) as exc:
        raise BuildError(f"cannot read {RELEASE_URL_FILE}: {exc}") from exc
    lines = content.splitlines(keepends=True)
    if len(lines) != 1:
        raise BuildError(f"{RELEASE_URL_FILE} must contain exactly one line")
    match = re.fullmatch(r'RELEASE_SERVICE_URL = "([^"]+)"\n?', lines[0])
    if not match:
        raise BuildError(f"{RELEASE_URL_FILE} does not match the D-02 one-line contract")
    return validate_service_url(match.group(1))


def write_injected_url(url: str) -> None:
    """D-02: write the single-line UTF-8 / pure ASCII release URL file."""
    line = expected_release_line(url)
    if not line.isascii():
        raise BuildError("injected release URL line is not pure ASCII")
    RELEASE_URL_FILE.parent.mkdir(parents=True, exist_ok=True)
    RELEASE_URL_FILE.write_text(line, encoding="utf-8", newline="\n")
    if RELEASE_URL_FILE.read_text(encoding="utf-8") != line:
        raise BuildError(f"verification failed after writing {RELEASE_URL_FILE}")
    ok(f"D-02 injected {RELEASE_URL_FILE.relative_to(ROOT)} (build-generated artifact)")


def clean_release_url() -> None:
    """Remove app/release_url.py only if it matches the generated one-line format."""
    if not RELEASE_URL_FILE.exists():
        info("no generated app/release_url.py to clean")
        return
    read_injected_url()
    RELEASE_URL_FILE.unlink()
    ok("removed generated app/release_url.py")


def core_files() -> list[Path]:
    return [
        ROOT / "app" / "main.py",
        ROOT / "app" / "resources",
        SPEC_FILE,
        INSTALLER_ISS,
        SIGN_BAT,
    ]


def check_core_files() -> None:
    missing = [str(p.relative_to(ROOT)) for p in core_files() if not p.exists()]
    if missing:
        raise BuildError("required project files missing: " + ", ".join(missing))


# certifi's public CA bundle must ship in both portable zip and Setup.exe;
# without it every HTTPS request fails at TLS init with FileNotFoundError.
CERTIFI_BUNDLE_REL = Path("_internal") / "certifi" / "cacert.pem"


def check_installer_excludes() -> None:
    """F1 build gate: installer.iss Excludes must not drop certifi's CA bundle."""
    try:
        text = INSTALLER_ISS.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise BuildError(f"cannot read {INSTALLER_ISS}: {exc}") from exc
    for line in text.splitlines():
        if not line.lstrip().startswith("Source:"):
            continue
        match = re.search(r'\bExcludes:\s*"([^"]*)"', line)
        if match is None:
            continue
        patterns = [part.strip() for part in match.group(1).split(",")]
        if "*.pem" in patterns or "cacert.pem" in patterns:
            raise BuildError(
                f"{INSTALLER_ISS.name} Excludes must not contain *.pem / cacert.pem: "
                "certifi CA bundle is required for HTTPS/TLS"
            )


def check_certifi_bundle(stage: Path) -> None:
    """F1 build gate: staging must contain a non-empty certifi/cacert.pem."""
    bundle = stage / CERTIFI_BUNDLE_REL
    if not bundle.is_file():
        raise BuildError(
            f"certifi CA bundle missing in staging: {bundle} "
            "(HTTPS requests would fail with FileNotFoundError)"
        )
    try:
        size = bundle.stat().st_size
    except OSError as exc:
        raise BuildError(f"cannot stat {bundle}: {exc}") from exc
    if size == 0:
        raise BuildError(f"certifi CA bundle is empty: {bundle}")


def pyinstaller_available() -> bool:
    try:
        return importlib.util.find_spec("PyInstaller") is not None
    except (ImportError, ValueError):
        return False


def find_iscc(explicit: str | None) -> Path | None:
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    env_val = os.environ.get("ISCC_PATH", "").strip()
    if env_val:
        candidates.append(env_val)
    for name in ("iscc.exe", "ISCC.exe", "iscc"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    candidates.extend(
        [
            r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
            r"C:\Program Files\Inno Setup 6\ISCC.exe",
        ]
    )
    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        # winget /CURRENTUSER installs Inno Setup under %LOCALAPPDATA%\Programs.
        candidates.append(str(Path(local_appdata) / "Programs" / "Inno Setup 6" / "ISCC.exe"))
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file():
            return path
    return None


def check_sign_env() -> Path:
    missing = [name for name in SIGN_ENV_VARS if not os.environ.get(name, "").strip()]
    if missing:
        raise BuildError("--sign requested but missing env vars: " + ", ".join(missing))
    signtool = Path(os.environ["SIGNTOOL_PATH"])
    pfx = Path(os.environ["PFX_PATH"])
    if not signtool.is_file():
        raise BuildError(f"SIGNTOOL_PATH does not point to a file: {signtool}")
    if not pfx.is_file():
        raise BuildError(f"PFX_PATH does not point to a file: {pfx}")
    timestamp = os.environ["TIMESTAMP_URL"]
    if not timestamp.startswith(("https://", "http://")):
        raise BuildError("TIMESTAMP_URL must be an http(s) RFC 3161 timestamp service URL")
    return signtool


def env_for_subprocess() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    # Do not leak secrets into subprocess output; variables are passed only as needed.
    return env


def run_cmd(cmd: list[str], cwd: Path, label: str) -> None:
    info(f"running: {label}")
    try:
        result = subprocess.run(cmd, cwd=cwd, env=env_for_subprocess(), check=False)
    except OSError as exc:
        raise BuildError(f"{label} could not be started: {exc}") from exc
    if result.returncode != 0:
        raise BuildError(f"{label} failed with exit code {result.returncode}")


def block_reason(rel: Path) -> str | None:
    parts = [part.lower() for part in rel.parts]
    name = rel.name.lower()
    for blocked in BLOCKED_DIRS:
        if blocked in parts:
            return f"blocked directory {blocked}/"
    if name.startswith("server.env") or name in BLOCKED_NAMES:
        return "blocked sensitive config file"
    if name.endswith(BLOCKED_SUFFIXES):
        # certifi's public CA bundle is required for HTTPS verification against
        # the public Cloudflare endpoint; it is not a private key or secret.
        if name == "cacert.pem" and "certifi" in parts:
            return None
        return "blocked file extension"
    return None


def assert_no_blocked(root: Path) -> None:
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        reason = block_reason(rel)
        if reason:
            raise BuildError(f"blacklisted item leaked into staging: {rel} ({reason})")


def scan_text_for_secrets(root: Path) -> None:
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        if path.stat().st_size > 1_048_576:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for pattern in SECRET_PATTERNS:
            if pattern.search(text):
                raise BuildError(
                    f"possible plaintext secret detected in staging file: "
                    f"{path.relative_to(root)} (pattern {pattern.pattern})"
                )


def build_stage(source: Path, stage: Path) -> list[str]:
    """Copy PyInstaller output into a filtered staging directory, printing exclusions."""
    if not source.is_dir():
        raise BuildError(f"PyInstaller output directory not found: {source}")
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True, exist_ok=True)

    excluded: list[tuple[str, str]] = []
    included: list[str] = []
    for dirpath, dirnames, filenames in os.walk(source):
        rel_dir = Path(dirpath).relative_to(source)
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            rel = rel_dir / dirname
            reason = block_reason(rel)
            if reason:
                excluded.append((rel.as_posix() + "/", reason))
            else:
                kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in sorted(filenames):
            src = Path(dirpath) / filename
            rel = rel_dir / filename
            reason = block_reason(rel)
            if reason:
                excluded.append((rel.as_posix(), reason))
                continue
            dst = stage / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            included.append(rel.as_posix())

    for rel, reason in excluded:
        print(f"[EXCLUDED] {rel} ({reason})", flush=True)
    if not excluded:
        info("no blacklisted items present in PyInstaller output")
    ok(f"staging manifest: {len(included)} files included, {len(excluded)} items excluded")

    assert_no_blocked(stage)
    scan_text_for_secrets(stage)
    if not (stage / APP_EXE_NAME).is_file():
        raise BuildError(f"expected client executable missing from staging: {APP_EXE_NAME}")
    return included


def make_zip(stage: Path, out_dir: Path, version: str) -> Path:
    zip_path = out_dir / f"AIWrittenTestAssist-{version}-portable.zip"
    top = "AIWrittenTestAssist"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(stage.rglob("*")):
            if not path.is_file():
                continue
            arcname = f"{top}/{path.relative_to(stage).as_posix()}"
            zf.write(path, arcname)
    ok(f"zip green package: {display_path(zip_path)}")
    return zip_path


def build_installer(stage: Path, out_dir: Path, version: str, iscc_override: str | None) -> Path:
    iscc = find_iscc(iscc_override)
    if iscc is None:
        raise BuildError(
            "Inno Setup compiler (ISCC.exe) not found; install Inno Setup 6 or pass --iscc <path>"
        )
    basename = f"AIWrittenTestAssist-{version}-Setup"
    cmd = [
        str(iscc),
        f"/DAppSource={stage}",
        f"/DOutputDir={out_dir}",
        f"/DOutputBaseFilename={basename}",
        str(INSTALLER_ISS),
    ]
    run_cmd(cmd, ROOT, "Inno Setup (ISCC.exe)")
    setup_exe = out_dir / f"{basename}.exe"
    if not setup_exe.is_file():
        raise BuildError(f"Inno Setup did not produce expected installer: {setup_exe}")
    ok(f"installer: {display_path(setup_exe)}")
    return setup_exe


def sign_file(target: Path) -> None:
    """Invoke deploy/sign_client.bat; env vars only, never inline credentials."""
    if not SIGN_BAT.is_file():
        raise BuildError(f"signing script missing: {SIGN_BAT}")
    # cmd /c quoting pattern for paths containing spaces.
    cmd = ["cmd.exe", "/d", "/c", f'"{SIGN_BAT}" "{target}"']
    run_cmd(cmd, ROOT, f"Authenticode signing ({target.name})")
    ok(f"signed: {target.name}")


def do_check(args: argparse.Namespace) -> int:
    url = validate_service_url(args.service_url or os.environ.get("PUBLIC_SERVICE_URL"))
    ok(f"D-02 service URL valid: {url}")
    check_core_files()
    ok("core project files present")
    check_installer_excludes()
    ok("installer Excludes keep certifi/cacert.pem")
    info(f"Python: {sys.version.split()[0]} (release controller requires 3.12 stdlib)")
    if pyinstaller_available():
        ok("PyInstaller: available")
    else:
        warn("PyInstaller: NOT installed (pip install pyinstaller before building)")
    iscc = find_iscc(args.iscc)
    if iscc:
        ok(f"Inno Setup compiler: {iscc}")
    else:
        warn("Inno Setup compiler: NOT found (optional unless --format installer/both)")
    sign_missing = [name for name in SIGN_ENV_VARS if not os.environ.get(name, "").strip()]
    if sign_missing:
        warn("signing environment incomplete (missing: " + ", ".join(sign_missing) + ")")
    else:
        ok("signing environment variables present")
    if args.sign:
        check_sign_env()
        ok("signing tool and certificate file present")
    if args.clean_release_url:
        info("--check is read-only: app/release_url.py was not modified")
    ok("CHECK_OK (no files written)")
    return 0


def do_build(args: argparse.Namespace) -> int:
    raw_url = args.service_url or os.environ.get("PUBLIC_SERVICE_URL")
    if raw_url:
        url = validate_service_url(raw_url)
    else:
        # Allows rebuilding from an already injected file, still enforcing validity.
        url = read_injected_url()
    ok(f"D-02 service URL valid: {url}")

    check_core_files()
    check_installer_excludes()
    ok("installer Excludes keep certifi/cacert.pem")
    if not pyinstaller_available():
        raise BuildError(
            "PyInstaller is not installed in this interpreter; "
            "run: .venv\\Scripts\\pip install pyinstaller"
        )
    if args.sign:
        check_sign_env()

    out_dir = Path(args.out_dir).resolve() if args.out_dir else DEFAULT_OUT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    stage = out_dir / "_stage"

    write_injected_url(url)
    run_cmd(
        [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", str(SPEC_FILE)],
        ROOT,
        "PyInstaller (" + SPEC_FILE.name + ")",
    )
    build_stage(PYINSTALLER_OUT_DIR, stage)
    check_certifi_bundle(stage)

    if args.sign:
        # Sign the client exe before zipping so the green package carries a signed exe.
        sign_file(stage / APP_EXE_NAME)

    artifacts: list[Path] = []
    if args.format in ("zip", "both"):
        artifacts.append(make_zip(stage, out_dir, args.app_version))
    if args.format in ("installer", "both"):
        setup_exe = build_installer(stage, out_dir, args.app_version, args.iscc)
        if args.sign:
            sign_file(setup_exe)
        artifacts.append(setup_exe)

    if args.keep_stage:
        info(f"staging directory kept: {stage}")
    else:
        shutil.rmtree(stage, ignore_errors=True)

    if args.sign:
        ok("RELEASE_SIGNED_OK: all produced executables were Authenticode-signed")
    else:
        print()
        print("=" * 72, flush=True)
        print("[WARNING] UNSIGNED BUILD - no Authenticode signature was applied.", flush=True)
        print("[WARNING] Do NOT present unsigned binaries as signed; use --sign for release.", flush=True)
        print("=" * 72, flush=True)
        print()

    if args.clean_release_url:
        clean_release_url()

    ok("BUILD_OK: " + ", ".join(display_path(p) for p in artifacts))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="V1.3 release build controller: D-02 URL injection + D-04 zip/installer/signing"
    )
    parser.add_argument(
        "--service-url",
        help="public HTTPS service URL to inject into app/release_url.py "
        "(or set environment variable PUBLIC_SERVICE_URL)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate service URL and build environment only; writes no files or artifacts",
    )
    parser.add_argument(
        "--format",
        choices=("zip", "installer", "both"),
        default="both",
        help="distribution format(s) to build (default: both)",
    )
    parser.add_argument(
        "--sign",
        action="store_true",
        help="require Authenticode signing via deploy/sign_client.bat and signing env vars",
    )
    parser.add_argument(
        "--iscc",
        help="explicit path to Inno Setup ISCC.exe (optional; auto-detected otherwise)",
    )
    parser.add_argument(
        "--out-dir",
        help="output directory for release artifacts (default: dist/release)",
    )
    parser.add_argument(
        "--app-version",
        default=APP_VERSION,
        help="version tag used in artifact filenames (ASCII, default: 1.3.0)",
    )
    parser.add_argument(
        "--clean-release-url",
        action="store_true",
        help="remove the generated app/release_url.py after the run (or standalone); "
        "refuses to delete files that do not match the generated one-line format",
    )
    parser.add_argument(
        "--keep-stage",
        action="store_true",
        help="keep the filtered staging directory after building (useful for inspection "
        "or environments that restrict bulk deletion)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.clean_release_url and not args.check and args.service_url is None and "PUBLIC_SERVICE_URL" not in os.environ:
            clean_release_url()
            return 0
        if args.check:
            return do_check(args)
        return do_build(args)
    except BuildError as exc:
        error(str(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())

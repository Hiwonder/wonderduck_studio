"""Check and schedule a signed WonderDuck runtime release from Studio."""

import hashlib
import json
import os
import pwd
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from app.system.runtime_config import RELEASE_VERSION, SHA256, software_build, software_version
from app.system.service_control import _run
from app.system.device_profile import profile_platform, read_device_profile


UNIT = "wonderduck-software-update"
BACKUP_ID = re.compile(r"\.software-update-[A-Za-z0-9_]+")
UPDATE_LOCK = threading.Lock()
CLOCK_SYNC_LOCK = threading.Lock()
CLOCK_SYNC_SERVICES = ("systemd-timesyncd.service", "ntp.service")
CLOCK_SYNC_TIMEOUT = 25
NETWORK_CHECK_TIMEOUT = 5
UPLOAD_LOCK = threading.Lock()
OFFLINE_FILES = {"source": "source.tar", "build": "build.tar"}


def available(root, compatible_path=Path("/proc/device-tree/compatible"),
              device_version_path=Path("/etc/robot/device-version.json")):
    if not (root / "scripts" / "update.py").is_file():
        return False
    try:
        profile = read_device_profile(device_version_path)
        entries = set(compatible_path.read_bytes().split(b"\0"))
        if b"rockchip,rk3566" in entries:
            detected = "RK3566"
        elif b"arduino,imola" in entries:
            detected = "UNOQ"
        else:
            return False
        configured = profile_platform(profile) if profile is not None else None
        return detected in {"RK3566", "UNOQ"} and configured in (None, detected)
    except (OSError, ValueError):
        return False


def release_order(version):
    match = RELEASE_VERSION.fullmatch(version) if isinstance(version, str) else None
    if not match:
        raise ValueError("无法读取当前软件版本")
    base, separator, development = version.partition("-dev.")
    suffix = (0, *map(int, development.split("."))) if separator else (1, 0, 0)
    return tuple(map(int, base.split("."))) + suffix


def run_updater(command, timeout):
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("检查更新超时，请重试") from error
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "无法获取软件更新")
    return result.stdout


def check_update_network(source):
    # Bound DNS and TCP together, including a nonstandard intranet port.
    probe = "import socket, sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=3).close()"
    try:
        subprocess.run([sys.executable, "-c", probe, source["host"], str(source["port"])],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=True, timeout=NETWORK_CHECK_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError("设备无法连接更新服务器，请检查网络连接后重试") from error


def update_source(updater):
    """Ask the updater for the effective source shared with terminal updates."""
    try:
        source = json.loads(run_updater(updater + ["--source-info"], 10))
        if (not isinstance(source, dict) or source.get("source") not in ("gitee", "github", "internal")
                or source.get("channel") not in ("main", "develop")
                or source.get("scheme") not in ("http", "https")
                or not isinstance(source.get("host"), str) or not source["host"]
                or type(source.get("port")) is not int or not 1 <= source["port"] <= 65535):
            raise ValueError()
        return source
    except (ValueError, TypeError, KeyError) as error:
        raise RuntimeError("无法读取更新来源") from error


def clock_synchronized():
    return _run(["/usr/bin/timedatectl", "show", "--property=NTPSynchronized", "--value"],
                "读取网络时间同步状态失败").strip() == "yes"


def clock_sync_service():
    output = _run(["/usr/bin/systemctl", "show", "--property=Id,LoadState,ActiveState",
                   *CLOCK_SYNC_SERVICES], "读取网络时间服务失败")
    installed = []
    for entry in output.strip().split("\n\n"):
        properties = dict(line.split("=", 1) for line in entry.splitlines() if "=" in line)
        name = properties.get("Id")
        if name in CLOCK_SYNC_SERVICES and properties.get("LoadState") == "loaded":
            if properties.get("ActiveState") == "active":
                return name
            installed.append(name)
    if installed:
        return installed[0]
    raise RuntimeError("设备未安装可用的网络时间同步服务")


def synchronize_clock():
    deadline = time.monotonic() + CLOCK_SYNC_TIMEOUT
    if CLOCK_SYNC_LOCK.acquire(timeout=CLOCK_SYNC_TIMEOUT):
        try:
            if clock_synchronized():
                return
            service = clock_sync_service()
            _run(["sudo", "-n", "/usr/bin/systemctl", "restart", service],
                 "启动网络时间同步失败")
            while time.monotonic() < deadline:
                if clock_synchronized():
                    return
                time.sleep(.25)
        finally:
            CLOCK_SYNC_LOCK.release()
    raise RuntimeError("网络时间同步超时，请检查设备是否能访问互联网后重试")


def active():
    result = subprocess.run(
        ["/usr/bin/systemctl", "is-active", f"{UNIT}.service", f"{UNIT}.timer"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    return result.returncode == 0


def status(root):
    running = active()
    try:
        job = json.loads((root / ".software-update-status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        job = None
    return {"active": running, "current": software_version(root), "job": job,
            "recovery_required": (root / ".software-update-recovery.json").exists(),
            "observed_monotonic": time.monotonic()}


def upload_location(root, client):
    digest = hashlib.sha256(client.encode("utf-8")).hexdigest()
    return root / (".software-update-upload-" + digest)


def restore_abandoned_upload(root, location):
    if location.exists() or active() or (root / ".software-update-recovery.json").exists():
        return
    for job in sorted(root.glob(".software-update-offline-*"), key=lambda path: path.stat().st_mtime, reverse=True):
        if job.is_symlink() or not job.is_dir():
            continue
        try:
            if (job / "owner").read_text(encoding="ascii") == location.name:
                job.rename(location)
                return
        except (OSError, UnicodeError):
            continue


def upload_package(root, client, kind, size, body):
    if kind not in OFFLINE_FILES:
        raise ValueError("离线更新包类型无效")
    limit = (2 if kind == "source" else 1) * 1024 ** 3 + 128 * 1024
    if not body or not 0 < size <= limit:
        raise ValueError("离线更新包大小无效")
    with UPLOAD_LOCK:
        location = upload_location(root, client)
        for directory in root.glob(".software-update-upload-*"):
            if (directory != location and not directory.is_symlink() and directory.is_dir()
                    and time.time() - directory.stat().st_mtime > 3600):
                shutil.rmtree(directory)
        location.mkdir(mode=0o700, exist_ok=True)
        if location.is_symlink():
            raise ValueError("离线更新暂存目录无效")
        descriptor, name = tempfile.mkstemp(dir=location, prefix=".upload-")
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as output:
                while body.remaining:
                    chunk = body.read(1024 * 1024)
                    if not chunk:
                        raise ValueError("离线更新包上传中断，请重新加载")
                    output.write(chunk)
            temporary.replace(location / OFFLINE_FILES[kind])
        finally:
            temporary.unlink(missing_ok=True)
    return {"uploaded": True}


def schedule_update(arguments, job_id, studio_port, socket_path):
    username = pwd.getpwuid(os.geteuid()).pw_name
    _run(["sudo", "-n", "/usr/bin/systemd-run", f"--unit={UNIT}", "--on-active=2s",
          "--timer-property=RemainAfterElapse=no", "--collect", f"--uid={username}",
          *arguments, "--job-id", job_id, "--studio-port", str(studio_port),
          "--robot-socket", str(socket_path)], "无法启动软件更新")


def start_offline(root, client, updater, current_order, installed_digest, socket_path, studio_port):
    with UPDATE_LOCK, UPLOAD_LOCK:
        if active():
            raise RuntimeError("软件更新正在进行")
        if (root / ".software-update-recovery.json").exists():
            raise RuntimeError("上次软件更新尚未恢复，请启动机器人服务以完成恢复")
        uploads = upload_location(root, client)
        if uploads.is_symlink():
            raise ValueError("离线更新暂存目录无效")
        paths = list(uploads / name for name in OFFLINE_FILES.values())
        if not paths[0].is_file():
            raise ValueError("请加载源码包")
        if not paths[1].is_file():
            raise ValueError("请加载构建包")
        manifest = json.loads(run_updater(updater + ["--offline", *map(str, paths), "--preflight"], 150))
        version, digest = manifest["version"], manifest["sha256"]
        candidate = release_order(version)
        if candidate < current_order:
            raise ValueError("更新版本无效或低于当前版本")
        if candidate == current_order and digest == installed_digest:
            raise ValueError("当前已安装此构建")
        job_id = secrets.token_hex(8)
        job = root / (".software-update-offline-" + job_id)
        (uploads / "owner").write_text(uploads.name, encoding="ascii")
        uploads.rename(job)
        try:
            schedule_update(updater + ["--offline", *[str(job / name) for name in OFFLINE_FILES.values()],
                                       "--version", version, "--expected-sha256", digest], job_id, studio_port, socket_path)
        except RuntimeError:
            if not active():
                job.rename(uploads)
                raise
    return {"accepted": True, "job_id": job_id, "version": version}


def rollback_backup(root):
    path = root / ".software-update-backup.json"
    try:
        if path.is_symlink():
            return None
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            return None
        backup_id, version = record.get("stage"), record.get("version")
        if not isinstance(backup_id, str) or not BACKUP_ID.fullmatch(backup_id) or not isinstance(version, str) or not version:
            return None
        directory = root / backup_id
        archive = directory / "previous.tar"
        if directory.is_symlink() or archive.is_symlink() or not archive.is_file():
            return None
        marker = (root / ".runtime-release.json").read_bytes()
        if hashlib.sha256(marker).hexdigest() != record.get("installed_marker_sha256"):
            return None
        return {"id": backup_id, "version": version}
    except (OSError, ValueError):
        return None


def schedule(updater, socket_path, studio_port, args):
    with UPDATE_LOCK:
        if active():
            raise RuntimeError("软件更新正在进行")
        root = Path(updater[1]).parent.parent
        if (root / ".software-update-recovery.json").exists():
            raise RuntimeError("上次软件更新尚未恢复，请启动机器人服务以完成恢复")
        run_updater(updater + ["--preflight"], 10)
        job_id = secrets.token_hex(8)
        schedule_update(updater + args, job_id, studio_port, socket_path)
    return {"accepted": True, "job_id": job_id}


def handle(root, socket_path, command, studio_port, client=""):
    language = command.get("language")
    if language not in ("zh", "en"):
        raise ValueError("更新语言无效")
    source = "gitee" if language == "zh" else "github"
    updater = [sys.executable, str(root / "scripts" / "update.py"), "--lang", language]
    if command.get("action") in ("offline-cancel", "offline-status"):
        with UPDATE_LOCK, UPLOAD_LOCK:
            location = upload_location(root, client)
            restore_abandoned_upload(root, location)
            if command["action"] == "offline-status":
                valid = location.is_dir() and not location.is_symlink()
                return {kind: valid and (location / name).is_file() for kind, name in OFFLINE_FILES.items()}
            if location.is_dir() and not location.is_symlink():
                shutil.rmtree(location)
        return {"accepted": True}
    if command.get("action") == "rollback":
        backup = rollback_backup(root)
        if not backup or command.get("backup_id") != backup["id"]:
            raise ValueError("版本回退备份已变化，请重新确认")
        return schedule(updater + ["--source", source], socket_path, studio_port, ["--rollback", backup["id"]])
    current, installed_sha256 = software_build(root)
    current_order = release_order(current)
    if command.get("action") == "offline-install":
        return start_offline(root, client, updater, current_order, installed_sha256, socket_path, studio_port)
    updater.extend(["--source", source])
    effective_source = update_source(updater)
    if command.get("action") == "check":
        check_update_network(effective_source)
        if effective_source["scheme"] == "https":
            synchronize_clock()
        latest = json.loads(run_updater(updater + ["--check"], 45))
        version, sha256 = latest["version"], latest.get("sha256")
        if not isinstance(sha256, str) or not SHA256.fullmatch(sha256):
            raise ValueError("发布包摘要无效")
        latest_order = release_order(version)
        if latest_order < current_order or (latest_order == current_order and sha256 == installed_sha256):
            return {"current": current, "version": None}
        result = {"current": current, "version": version, "sha256": sha256}
        if effective_source["source"] == "internal":
            result["source"] = "internal"
        release_notes = latest.get("release_notes")
        if latest_order > current_order and isinstance(release_notes, str) and release_notes.strip():
            result["release_notes"] = release_notes.strip()
        return result
    if command.get("action") != "install":
        raise ValueError("更新操作无效")
    version = command.get("version")
    valid_version = (isinstance(version, str) and RELEASE_VERSION.fullmatch(version)
                     and ("-dev." in version) == (effective_source["channel"] == "develop"))
    if not valid_version:
        raise ValueError("更新版本无效或低于当前版本")
    requested_order = release_order(version)
    if requested_order < current_order:
        raise ValueError("更新版本无效或低于当前版本")
    sha256 = command.get("sha256")
    if sha256 is not None and (not isinstance(sha256, str) or not SHA256.fullmatch(sha256)):
        raise ValueError("发布包摘要无效")
    if requested_order == current_order and (sha256 is None or sha256 == installed_sha256):
        raise ValueError("请重新检查更新，确认可用的新构建")
    build_args = ["--expected-sha256", sha256] if sha256 is not None else []
    return schedule(updater, socket_path, studio_port, ["--version", version, *build_args])

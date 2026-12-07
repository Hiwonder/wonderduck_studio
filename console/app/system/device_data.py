"""Validate and apply device-owned data using the existing Studio stores."""

from contextlib import contextmanager
import fcntl
import http.client
import importlib.util
import json
import os
from pathlib import Path
import socket
from urllib.parse import parse_qs
import uuid

from app.sensors.qmi_calibration import validate_profile
from app.robot.robotd_state import query_robotd
from app.system import software_update
from vendor.action_editor.csv_document import MAX_ACTION_CSV_BYTES
from vendor.action_editor.offset_profile import MAX_OFFSET_PROFILE_BYTES


CALIBRATION_ROOT = Path("/etc/robot")
SETTINGS = frozenset((
    "controls", "head-tracking", "coordinated-tracking", "person-follow", "pickup-after",
    "tracking-phases", "person-phases", "pickup-after-phases", "gamepad-idle",
    "color-presets", "mouth-sound-choice",
))
LIMITS = {
    "action": MAX_ACTION_CSV_BYTES, "servo-offsets": MAX_OFFSET_PROFILE_BYTES,
    "head-imu": 256 * 1024, "body-imu-accel": 256 * 1024, "body-imu-gyro": 256 * 1024,
    "network-announcement": 65536, "mouth-audio": 65536,
    "tof-calibration": 65536,
    **dict.fromkeys(SETTINGS, 65536),
}


@contextmanager
def installation_guard(root):
    with software_update.UPDATE_LOCK:
        descriptor = os.open(root / ".software-update.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError("软件更新正在进行") from error
            if software_update.active():
                raise RuntimeError("软件更新正在进行")
            if (root / ".software-update-recovery.json").exists():
                raise RuntimeError("上次软件更新尚未恢复，请启动机器人服务以完成恢复")
            yield
        finally:
            os.close(descriptor)


class SettingsConnection(http.client.HTTPConnection):
    def connect(self):
        last_error = None
        for path in ("/run/robotd/device-settings.sock", "/run/webpadd/device-settings.sock"):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            try:
                sock.connect(path)
            except (FileNotFoundError, ConnectionRefusedError) as error:
                sock.close()
                last_error = error
                continue
            self.sock = sock
            return
        raise last_error


def import_settings(kind, value):
    connection = SettingsConnection("localhost", timeout=8)
    try:
        connection.request("POST", "/" + kind,
                           body=json.dumps(value, allow_nan=False).encode(),
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 204:
            detail = response.read(4096).decode(errors="replace")
            if response.status == 400:
                raise ValueError(detail or "配置文件无效")
            raise RuntimeError(detail or "无法保存设备配置")
    finally:
        connection.close()


def export_settings():
    connection = SettingsConnection("localhost", timeout=8)
    try:
        connection.request("GET", "/snapshot")
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError("无法读取设备参数")
        data = response.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError("设备参数过大")
        value = read_json(data.decode("utf-8"))
        if set(value) != SETTINGS:
            raise ValueError("设备参数不完整")
        return value
    finally:
        connection.close()


def snapshot(server):
    """Export validated settings and calibration records without entering maintenance."""
    if getattr(server.controller, "calibration_busy", lambda: False)():
        raise RuntimeError("IMU 标定正在进行")
    values = export_settings()
    values["network-announcement"] = server.network_announcement.snapshot()
    values["mouth-audio"] = server.mouth_audio.snapshot()
    values["tof-calibration"] = query_robotd(server.controller.path,
        (("robot.getTofOffset", {}),), timeout=3)["robot.getTofOffset"]
    items = []
    for kind, value in values.items():
        content = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if len(content.encode("utf-8")) > LIMITS[kind]:
            raise ValueError("设备参数过大")
        items.append(dict(kind=kind, name=kind + ".json", content=content))

    auxiliary = getattr(server, "auxiliary_imu", None)
    if auxiliary is not None:
        with auxiliary.lock:
            if auxiliary.calibration.snapshot()["active"]:
                raise RuntimeError("IMU 标定正在进行")
            if auxiliary.calibration.store.path.is_file():
                profile = auxiliary.calibration.store.load()
                items.append(dict(kind="head-imu", name="head-imu.json",
                                  content=json.dumps(profile, ensure_ascii=False, allow_nan=False)))

    # The active files contain full raw acquisition histories. The validators
    # need the compact measurement and verification statistics, not samples.
    from vendor.imu.imu_accel_calibration import validate_report as validate_accel
    for kind, filename, remove in (("body-imu-accel", "imu-accel.json", "attempts"),
                                   ("body-imu-gyro", "imu-gyro-fixed.json", "raw_samples")):
        path = CALIBRATION_ROOT / filename
        if not path.is_file():
            continue
        value = read_json(path.read_text(encoding="utf-8"))
        value.pop(remove, None)
        port = value.get("source", {}).get("port")
        if kind == "body-imu-accel":
            validate_accel(value, port, require_installed=True)
        else:
            script = Path(__file__).resolve().parents[2] / "vendor/imu/imu-calibrate-gyro.py"
            spec = importlib.util.spec_from_file_location("export_gyro_calibration", script)
            if spec is None or spec.loader is None:
                raise RuntimeError("无法加载陀螺仪标定检查")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.validate_report(value, port)
        content = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if len(content.encode("utf-8")) > LIMITS[kind]:
            raise ValueError("IMU 标定文件过大")
        items.append(dict(kind=kind, name=filename, content=content))

    documents = server.action_documents
    for kind, directory, operation in (("action", documents.directory, "parse"),):
        for path in sorted(directory.glob("*.csv")):
            if path.is_symlink() or not path.is_file():
                continue
            if path.stat().st_size > LIMITS[kind]:
                raise ValueError("设备文件过大")
            content = path.read_text(encoding="utf-8-sig")
            documents.handle(dict(operation=operation, content=content))
            items.append(dict(kind=kind, name=path.name, content=content))
            if len(items) > 256:
                raise ValueError("设备文件过多")
    return {"items": items}


def read_upload(kind, length, body):
    if kind not in LIMITS or not 0 < length <= LIMITS[kind] or body is None:
        raise ValueError("设备文件类型或大小无效")
    content = body.read(length)
    if len(content) != length:
        raise ValueError("设备文件上传中断")
    return content.decode("utf-8-sig")


def read_json(content):
    def invalid_constant(value):
        raise ValueError(f"Invalid JSON constant: {value}")

    value = json.loads(content, parse_constant=invalid_constant)
    if not isinstance(value, dict):
        raise ValueError("设备配置文件必须为 JSON 对象")
    return value


def apply(server, kind, query, content):
    if kind in ("action", "servo-offsets"):
        params = parse_qs(query, keep_blank_values=True)
        name, overwrite = params.get("name", []), params.get("overwrite", ["false"])
        if len(name) != 1 or overwrite not in (["true"], ["false"]):
            raise ValueError("文件名或覆盖选项无效")
        document_key, suffix = ("document", "") if kind == "action" else ("offsets", "_offsets")
        document = server.action_documents.handle(dict(operation="parse" + suffix, content=content))[document_key]
        if kind == "servo-offsets":
            document = {str(key): value for key, value in document.items()}
        return server.action_documents.handle(dict(operation="save" + suffix, name=name[0],
                                                   overwrite=overwrite == ["true"],
                                                   **{document_key: document}))
    value = read_json(content)
    if kind == "head-imu":
        auxiliary = server.auxiliary_imu
        if auxiliary is None:
            raise ValueError("头部 IMU 已禁用")
        with server.controller.lock, auxiliary.lock:
            if server.controller.calibration_busy() or auxiliary.calibration.snapshot()["active"]:
                raise ValueError("IMU 标定正在进行")
            profile = dict(validate_profile(value), revision=uuid.uuid4().hex)
            auxiliary.calibration.store.save(profile)
        return {"applied": True}
    if kind == "network-announcement":
        return server.network_announcement.save(value.get("enabled"))
    if kind == "mouth-audio":
        return server.mouth_audio.save(value.get("enabled"))
    if kind == "tof-calibration":
        if set(value) != {"offset_mm"} or type(value["offset_mm"]) is not int or not -2480 <= value["offset_mm"] <= 2480:
            raise ValueError("ToF 校准偏差无效")
        result = query_robotd(server.controller.path, (("robot.setTofOffset", value),), timeout=5)["robot.setTofOffset"]
        if result.get("accepted") is not True:
            raise RuntimeError(result.get("reason") or "无法保存 ToF 校准")
        return {"applied": True}
    import_settings(kind, value)
    return {"applied": True}

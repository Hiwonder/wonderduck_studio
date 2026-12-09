"""Download and apply the six standard models, one at a time."""

from concurrent.futures import ThreadPoolExecutor
import copy
from contextlib import ExitStack, contextmanager, nullcontext
from functools import partial
import hashlib
from http.client import HTTPException
import json
import logging
from pathlib import Path
import re
import tempfile
import threading
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

from app.models.model_management import ModelUncertainError, RPC_TIMEOUT
from app.system.device_profile import profile_platform


ONLINE_MODELS = (
    ("ground_pick", "ground_pick.onnx"),
    ("sitstand", "sitstand.onnx"),
    ("stand", "stand.onnx"),
    ("walk", "velocity.onnx"),
    ("kick_left", "ball_kick_left.onnx"),
    ("kick_right", "ball_kick_right.onnx"),
)
DOWNLOAD_TIMEOUT = 20
DOWNLOAD_CHUNK_SIZE = 64 * 1024
REST_TIMEOUT = 120
REST_POLL_INTERVAL = .25
VERSION_FILE = "model-version.json"
ONLINE_MODEL_DIRECTORY = "https://wonderrl.hiwonder.com.cn/download/WonderDuck/"
DEVICE_VERSION_FILE = Path("/etc/robot/device-version.json")
VERSION_LIMIT = 16 * 1024
VERSION_PATTERN = re.compile(r"(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})\Z")
SHA256 = re.compile(r"[0-9a-f]{64}")


def directory_file_url(address, name):
    if not isinstance(address, str) or not address.strip():
        raise ValueError("请填写模型目录地址")
    try:
        parts = urlsplit(address.strip())
        _ = parts.port  # Validate an explicitly supplied port.
    except ValueError as error:
        raise ValueError("模型目录地址无效") from error
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.fragment
            or parts.username is not None or parts.password is not None):
        raise ValueError("请填写有效的 HTTP 或 HTTPS 模型目录地址")
    directory = parts.path.rstrip("/") + "/"
    return urlunsplit((parts.scheme, parts.netloc, directory + name, parts.query, ""))


def model_urls(address):
    return [(slot, name, directory_file_url(address, name)) for slot, name in ONLINE_MODELS]


def parse_versions(raw, label):
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{label}版本文件不是有效的 JSON") from error
    if not isinstance(data, dict):
        raise ValueError(f"{label}版本文件格式无效")
    result = {}
    for key in ("hardware_version", "image_version"):
        value = data.get(key)
        if not isinstance(value, str) or not VERSION_PATTERN.fullmatch(value):
            raise ValueError(f"{label}版本文件的 {key} 必须为三段数字，例如 1.0.0")
        result[key] = value
    if "device_profile" in data:
        profile = data["device_profile"]
        try:
            profile_platform(profile)
        except ValueError as error:
            raise ValueError(f"{label}设备配置码无效") from error
        result["device_profile"] = profile
    if "models" in data:
        models = data["models"]
        if not isinstance(models, dict):
            raise ValueError(f"{label}模型版本清单格式无效")
        for slot, model in models.items():
            if (not isinstance(slot, str) or not isinstance(model, dict)
                    or not isinstance(model.get("version"), str)
                    or not VERSION_PATTERN.fullmatch(model["version"])
                    or not isinstance(model.get("sha256"), str)
                    or not SHA256.fullmatch(model["sha256"])):
                raise ValueError(f"{label}模型版本清单格式无效")
        result["models"] = {slot: {"version": model["version"], "sha256": model["sha256"]}
                            for slot, model in models.items()}
    return result


def device_versions(path=DEVICE_VERSION_FILE):
    try:
        with Path(path).open("rb") as stream:
            content = stream.read(VERSION_LIMIT + 1)
    except OSError as error:
        raise ValueError(f"无法读取本机版本文件 {path}：{error.strerror or error}") from error
    if len(content) > VERSION_LIMIT:
        raise ValueError("本机版本文件过大")
    return parse_versions(content, "本机")


def compare_versions(current, required):
    def numbers(value):
        return tuple(map(int, value.split(".")))
    if numbers(current["hardware_version"]) < numbers(required["hardware_version"]):
        return "hardware_incompatible"
    if numbers(current["image_version"]) < numbers(required["image_version"]):
        return "image_too_old"
    return "compatible"


class OnlineModelUpdater:
    def __init__(self, manager, control_factory, opener=urlopen, version_path=DEVICE_VERSION_FILE,
                 directory_url=ONLINE_MODEL_DIRECTORY):
        self.manager = manager
        self.control_factory = control_factory
        self.control = None
        self.opener = opener
        self.version_path = Path(version_path)
        self.directory_url = directory_url
        self.lock = threading.Lock()
        self.operation_lock = threading.Lock()
        self.job = None

    @contextmanager
    def manual_operation(self):
        if not self.operation_lock.acquire(blocking=False):
            raise ValueError("已有模型更新正在进行")
        try:
            with self._motion_control() as control:
                self.control = control
                try:
                    rested = self._prepare_for_update(None)
                    try:
                        yield partial(self._require_update_ready, rested=rested), rested
                    except ModelUncertainError as error:
                        raise ModelUncertainError(f"{error}；未自动启动，请确认模型状态") from error
                    except ValueError as error:
                        if rested:
                            try:
                                self._resume()
                            except Exception as resume_error:
                                raise ValueError(f"{error}；重新启动失败：{resume_error}") from resume_error
                        raise
                    except Exception as error:
                        raise ModelUncertainError(f"模型操作结果未知：{error}；未自动启动，请检查模型状态") from error
                    else:
                        if rested:
                            try:
                                self._resume()
                            except Exception as error:
                                raise ValueError(f"模型操作已完成，但重新启动失败：{error}") from error
                finally:
                    self.control = None
        finally:
            self.operation_lock.release()

    def status(self):
        with self.lock:
            return {"job": copy.deepcopy(self.job)}

    def check(self, address=None):
        address = self.directory_url if address is None else address
        url = directory_file_url(address, VERSION_FILE)
        current = device_versions(self.version_path)
        try:
            with self.opener(Request(url, headers={"Accept-Encoding": "identity"}), timeout=DOWNLOAD_TIMEOUT) as response:
                raw_size = response.headers.get("Content-Length")
                if raw_size is not None:
                    try:
                        expected = int(raw_size)
                    except ValueError as error:
                        raise ValueError("服务器模型版本文件大小无效") from error
                    if expected < 0 or expected > VERSION_LIMIT:
                        raise ValueError("服务器模型版本文件大小无效")
                content = response.read(VERSION_LIMIT + 1)
                if raw_size is not None and len(content) != expected:
                    raise ValueError("服务器模型版本文件下载不完整")
        except HTTPError as error:
            raise ValueError(f"无法读取服务器模型版本文件：HTTP {error.code}") from error
        except (URLError, OSError, TimeoutError) as error:
            raise ValueError(f"无法读取服务器模型版本文件：{error}") from error
        if len(content) > VERSION_LIMIT:
            raise ValueError("服务器模型版本文件过大")
        required = parse_versions(content, "服务器")
        return dict(status=compare_versions(current, required), current=current, required=required)

    def _download(self, url, target=None, progress=None):
        checksum = hashlib.sha256()
        size = 0
        try:
            request = Request(url, headers={"Accept-Encoding": "identity"})
            with self.opener(request, timeout=DOWNLOAD_TIMEOUT) as response:
                raw_size = response.headers.get("Content-Length")
                try:
                    total = int(raw_size) if raw_size is not None else None
                except ValueError as error:
                    raise ValueError("服务器返回的文件大小无效") from error
                if total is not None and total < 0:
                    raise ValueError("服务器返回的文件大小无效")
                if progress is not None:
                    progress(total=total)
                while chunk := response.read(DOWNLOAD_CHUNK_SIZE):
                    if target is not None:
                        target.write(chunk)
                    checksum.update(chunk)
                    size += len(chunk)
                    if progress is not None:
                        progress(downloaded=size)
                if total is not None and size != total:
                    raise ValueError("模型下载不完整")
                if size == 0:
                    raise ValueError("下载的模型为空")
        except HTTPError as error:
            raise ValueError(f"下载失败：HTTP {error.code}") from error
        except (URLError, OSError, HTTPException) as error:
            raise ValueError(f"下载失败：{error}") from error
        return size, checksum.hexdigest()

    def _model_state(self):
        enabled, models = self.manager._loaded()
        if not enabled:
            raise ValueError("实机未启用策略模型")
        return ({model["id"]: model["sha256"] for model in models},
                self.manager.model_versions(models))

    @staticmethod
    def _version_status(current_version, remote_version):
        if current_version is None or remote_version is None:
            return "unknown"
        current = tuple(map(int, current_version.split(".")))
        remote = tuple(map(int, remote_version.split(".")))
        if remote < current:
            return "downgrade"
        if remote == current:
            return "same_version_changed"
        return "upgrade"

    def _validate_selection(self, selection, urls, compatibility):
        if not isinstance(selection, dict) or not selection or set(selection) - {slot for slot, _, _ in urls}:
            raise ValueError("请先检测并选择要更新的模型")
        current, versions = self._model_state()
        remote_models = compatibility.get("required", {}).get("models", {})
        for slot, item in selection.items():
            if not isinstance(item, dict) or any(
                    not isinstance(item.get(key), str) or not SHA256.fullmatch(item[key])
                    for key in ("sha256", "current_sha256")):
                raise ValueError("更新列表无效，请重新检测")
            if current.get(slot) != item["current_sha256"]:
                raise ValueError("当前模型已变化，请重新检测更新")
            if item["sha256"] == item["current_sha256"]:
                raise ValueError("所选模型已是最新版本，请重新检测")
            remote = remote_models.get(slot)
            version = remote["version"] if remote else None
            current_version = versions.get(slot, {}).get("version")
            if (item.get("version") != version or item.get("current_version") != current_version
                    or (remote is not None and item["sha256"] != remote["sha256"])):
                raise ValueError("模型版本或服务器清单已变化，请重新检测更新")
            version_status = self._version_status(current_version, version)
            if version_status == "downgrade":
                raise ValueError("服务器模型版本低于当前版本，禁止降级")
            if version_status != "upgrade" and item.get("allow_unknown") is not True:
                raise ValueError("模型版本无法确定，请人工选择并确认更新")

    def preview(self, address=None):
        address = self.directory_url if address is None else address
        compatibility = self.check(address)
        if compatibility["status"] != "compatible":
            return compatibility
        current, versions = self._model_state()
        remote_models = compatibility.get("required", {}).get("models", {})
        updates, failed = [], []
        for slot, filename, url in model_urls(address):
            if not SHA256.fullmatch(current.get(slot, "")):
                failed.append(dict(id=slot, error="该模型当前未加载，无法比较版本"))
                continue
            try:
                remote = remote_models.get(slot)
                if remote is None:
                    _, sha256 = self._download(url)
                else:
                    sha256 = remote["sha256"]
            except ValueError as error:
                failed.append(dict(id=slot, error=str(error)))
                continue
            if (sha256 == current[slot] and remote is not None
                    and versions.get(slot, {}).get("version") != remote["version"]):
                try:
                    self.manager.record_model_version(slot, sha256, remote["version"])
                except (OSError, ValueError) as error:
                    failed.append(dict(id=slot, error=f"无法记录当前模型版本：{error}"))
                continue
            if sha256 != current[slot]:
                version = remote["version"] if remote else None
                current_version = versions.get(slot, {}).get("version")
                version_status = self._version_status(current_version, version)
                if version_status == "downgrade":
                    failed.append(dict(id=slot, error=f"服务器版本 {version} 低于当前版本 {current_version}"))
                    continue
                updates.append(dict(slot=slot, filename=filename, sha256=sha256,
                                    current_sha256=current[slot], version=version,
                                    current_version=current_version, version_status=version_status,
                                    default_selected=version_status == "upgrade"))
        return dict(**compatibility, updates=updates, failed=failed)

    def start(self, address=None, *, selection=None):
        address = self.directory_url if address is None else address
        urls = model_urls(address)
        if not self.operation_lock.acquire(blocking=False):
            raise ValueError("已有模型更新正在进行")
        try:
            compatibility = self.check(address)
            if compatibility["status"] != "compatible":
                self.operation_lock.release()
                return {"compatibility": compatibility}
            if selection is None:
                current, versions = self._model_state()
                remote_models = compatibility.get("required", {}).get("models", {})
                selection = {}
                for slot, _, _ in urls:
                    remote = remote_models.get(slot)
                    if remote is None or not SHA256.fullmatch(current.get(slot, "")):
                        continue
                    current_version = versions.get(slot, {}).get("version")
                    if remote["sha256"] == current[slot]:
                        if current_version != remote["version"]:
                            self.manager.record_model_version(slot, current[slot], remote["version"])
                        continue
                    if self._version_status(current_version, remote["version"]) == "upgrade":
                        selection[slot] = dict(sha256=remote["sha256"], current_sha256=current[slot],
                                               version=remote["version"], current_version=current_version)
                if not selection:
                    raise ValueError("没有可自动更新的较新模型版本，请先检测并手动选择")
            self._validate_selection(selection, urls, compatibility)
            urls = [entry for entry in urls if entry[0] in selection]
            selection = copy.deepcopy(selection)
            with self.lock:
                job_id = uuid.uuid4().hex
                self.job = dict(id=job_id, state="running", rest=dict(state="requesting", error=None),
                                resume=dict(state="waiting", error=None), items=[
                    dict(slot=slot, filename=name, state="waiting", downloaded=0, total=None, error=None)
                    for slot, name, _ in urls
                ])
                worker = threading.Thread(target=self._run, args=(job_id, urls, selection, address), name="model-download", daemon=True)
                worker.start()
                return {"job": copy.deepcopy(self.job)}
        except BaseException:
            with self.lock:
                self.job = None
            self.operation_lock.release()
            raise

    def _item(self, job_id, index, **changes):
        with self.lock:
            if self.job and self.job["id"] == job_id:
                self.job["items"][index].update(changes)

    def _rest(self, job_id, state, error=None):
        with self.lock:
            if self.job and self.job["id"] == job_id and self.job["state"] == "running":
                self.job["rest"] = dict(state=state, error=error)

    def _resume_state(self, job_id, state, error=None):
        with self.lock:
            if self.job and self.job["id"] == job_id and self.job["state"] == "running":
                self.job["resume"] = dict(state=state, error=error)

    def _rest_status(self):
        status = self.manager.query((("robot.policies", {}),), timeout=RPC_TIMEOUT)["robot.policies"]
        if (not isinstance(status, dict) or status.get("rest_phase") not in ("idle", "resting", "rested", "failed")
                or type(status.get("motion_enabled")) is not bool):
            raise ValueError("无法确认机器人休息状态，请检查控制程序版本")
        return status["rest_phase"], status["motion_enabled"]

    def _require_update_ready(self, *, rested):
        if self.control is not None:
            self.control.verify()
        phase, enabled = self._rest_status()
        if enabled or phase == "resting":
            raise ValueError("策略仍在运行或休息动作尚未结束")
        if rested and phase != "rested":
            raise ValueError("机器人已离开休息状态")

    def _motion_control(self):
        phase, enabled = self._rest_status()
        if not enabled and phase != "resting":
            return nullcontext()
        return self.control_factory()

    def _resume(self):
        self._require_update_ready(rested=True)
        for method, params, label in (("robot.init", {}, "初始化"),
                                       ("robot.enable", {"on": True, "toggle": False}, "开启策略")):
            reply = self.control.query(((method, params),), timeout=RPC_TIMEOUT)[method]
            if not isinstance(reply, dict) or type(reply.get("accepted")) is not bool:
                raise ValueError(f"{label}结果未确认")
            if not reply["accepted"]:
                raise ValueError(f"{label}被拒绝：{reply.get('reason') or '未知原因'}")
        deadline = time.monotonic() + REST_TIMEOUT
        while True:
            status = self.manager.query((("robot.policies", {}),), timeout=RPC_TIMEOUT)["robot.policies"]
            if (not isinstance(status, dict) or type(status.get("enabled")) is not bool
                    or type(status.get("motion_enabled")) is not bool or type(status.get("homed")) is not bool):
                raise ValueError("无法确认机器人启动状态")
            if not status["enabled"]:
                raise ValueError("机器人未加载策略")
            if not status["motion_enabled"]:
                raise ValueError("策略未保持开启")
            if status["homed"]:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError("等待机器人初始化完成超时")
            time.sleep(REST_POLL_INTERVAL)

    def _begin_rest(self, job_id):
        phase, enabled = self._rest_status()
        if phase == "rested":
            if enabled:
                raise ValueError("机器人休息状态不一致")
            return True
        if phase != "resting":
            reply = self.control.query((("robot.rest", {}),), timeout=RPC_TIMEOUT)["robot.rest"]
            if not isinstance(reply, dict) or type(reply.get("accepted")) is not bool:
                raise ValueError("休息请求结果未确认")
            if not reply["accepted"]:
                # Another client may have started the same rest between the two requests.
                phase, enabled = self._rest_status()
                if phase == "rested" and not enabled:
                    return True
                if phase != "resting":
                    raise ValueError(f"机器人拒绝休息：{reply.get('reason') or '未知原因'}")
        self._rest(job_id, "resting")
        return False

    def _wait_rest(self):
        deadline = time.monotonic() + REST_TIMEOUT
        while True:
            phase, enabled = self._rest_status()
            if phase == "rested":
                if enabled:
                    raise ValueError("机器人休息状态不一致")
                return
            if phase == "failed":
                raise ValueError("机器人休息失败")
            if phase != "resting":
                raise ValueError("机器人休息被中断")
            if time.monotonic() >= deadline:
                raise TimeoutError("等待机器人休息完成超时")
            time.sleep(REST_POLL_INTERVAL)

    def _prepare_for_update(self, job_id):
        if self.control is None:
            self._require_update_ready(rested=False)
            self._rest(job_id, "policy_stopped")
            return None
        try:
            if not self._begin_rest(job_id):
                self._wait_rest()
            self._require_update_ready(rested=True)
        except Exception as error:
            reason = str(error) or "休息状态未确认"
            try:
                reply = self.control.query((("robot.enable", {"on": False, "toggle": False}),),
                                           timeout=RPC_TIMEOUT)["robot.enable"]
                if not isinstance(reply, dict) or reply.get("accepted") is not True:
                    detail = reply.get("reason") if isinstance(reply, dict) else None
                    raise ValueError(detail or "停用策略的请求未获确认")
                self._require_update_ready(rested=False)
            except Exception as disable_error:
                message = f"休息未完成：{reason}；无法确认可更新模型：{disable_error}"
                self._rest(job_id, "failed", message)
                raise ValueError(message) from disable_error
            self._rest(job_id, "policy_disabled", reason)
            logging.warning("Model update proceeding with policies disabled after rest failed: %s", reason)
            return False
        self._rest(job_id, "rested")
        return True

    def _skip_pending(self, job_id, reason):
        with self.lock:
            if self.job and self.job["id"] == job_id:
                for item in self.job["items"]:
                    if item["state"] in ("waiting", "downloading", "downloaded"):
                        item.update(state="not_started", error=reason)

    def _run(self, job_id, urls, selection, address):
        uncertain = False
        control = None
        control_entered = False
        try:
            control = self._motion_control()
            self.control = control.__enter__()
            control_entered = True
            with ExitStack() as files:
                worker = files.enter_context(ThreadPoolExecutor(max_workers=1, thread_name_prefix="model-update-rest"))
                preparation = worker.submit(self._prepare_for_update, job_id)
                candidates = []
                for index, (slot, filename, url) in enumerate(urls):
                    if preparation.done() and preparation.exception() is not None:
                        break
                    self._item(job_id, index, state="downloading")
                    try:
                        downloaded = files.enter_context(tempfile.TemporaryFile())
                        size, sha = self._download(url, downloaded, partial(self._item, job_id, index))
                        if sha != selection[slot]["sha256"]:
                            raise ValueError("服务器模型已变化，请重新检测更新")
                        self._item(job_id, index, state="downloaded")
                        candidates.append((index, slot, filename, downloaded, size))
                    except ValueError as error:
                        self._item(job_id, index, state="failed", error=str(error) or "下载失败")
                    except Exception as error:
                        logging.exception("online model download failed for %s", filename)
                        self._item(job_id, index, state="failed", error=str(error) or "下载失败")
                try:
                    rested = preparation.result()
                except ValueError as error:
                    self._skip_pending(job_id, str(error))
                    return
                before_apply = partial(self._require_update_ready, rested=rested)
                for index, slot, filename, downloaded, size in candidates:
                    try:
                        before_apply()
                    except Exception as error:
                        reason = str(error) or "机器人状态未确认"
                        self._rest(job_id, "failed", reason)
                        self._skip_pending(job_id, f"暂不能更新模型：{reason}")
                        break
                    try:
                        downloaded.seek(0)
                        self._item(job_id, index, state="applying")
                        compatibility = self.check(address)
                        if compatibility["status"] != "compatible":
                            raise ValueError("设备版本不再符合服务器模型要求")
                        self._validate_selection({slot: selection[slot]}, urls, compatibility)
                        checks = {
                            "expected_sha256": selection[slot]["sha256"],
                            "expected_current_sha256": selection[slot]["current_sha256"],
                            "expected_current_version": selection[slot].get("current_version"),
                        }
                        if selection[slot].get("version") is not None:
                            checks["model_version"] = selection[slot]["version"]
                        result = self.manager.apply(slot, downloaded, size, filename, before_apply=before_apply, **checks)
                        if (not isinstance(result, dict) or result.get("status") not in ("applied", "unchanged")
                                or result.get("model", {}).get("id") != slot):
                            raise ModelUncertainError("模型更新结果不完整，请刷新模型列表确认")
                        self._item(job_id, index, state=result["status"])
                    except ModelUncertainError as error:
                        uncertain = True
                        self._item(job_id, index, state="uncertain", error=str(error))
                        self._skip_pending(job_id, "前一项更新结果未确认")
                        break
                    except ValueError as error:
                        self._item(job_id, index, state="failed", error=str(error) or "模型更新失败")
                    except Exception:
                        uncertain = True
                        logging.exception("online model update failed for %s", filename)
                        self._item(job_id, index, state="uncertain", error="更新过程异常，请刷新模型列表确认")
                        self._skip_pending(job_id, "前一项更新结果未确认")
                        break
        except Exception as error:
            logging.exception("online model update stopped unexpectedly")
            if self.status()["job"]["rest"]["state"] == "requesting":
                self._rest(job_id, "failed", str(error) or "控制会话未就绪")
            self._skip_pending(job_id, f"更新未完成：{str(error) or '服务异常'}")
        finally:
            try:
                rest = self.status()["job"]["rest"]
                if rest["state"] == "rested" and not uncertain:
                    self._resume_state(job_id, "starting")
                    try:
                        self._resume()
                    except Exception as error:
                        self._resume_state(job_id, "failed", str(error) or "启动状态未确认")
                    else:
                        self._resume_state(job_id, "started")
                elif uncertain:
                    self._resume_state(job_id, "skipped", "模型更新结果未知，请先检查模型状态")
                elif rest["state"] == "policy_disabled":
                    self._resume_state(job_id, "skipped", f"{rest['error']}，策略保持停用")
                elif rest["state"] == "policy_stopped":
                    self._resume_state(job_id, "skipped", "策略保持停用")
                else:
                    self._resume_state(job_id, "skipped", rest["error"] or "机器人状态未确认")
            finally:
                self.control = None
                try:
                    if control_entered:
                        control.__exit__(None, None, None)
                except Exception:
                    logging.exception("cannot close model update control")
                finally:
                    with self.lock:
                        if self.job and self.job["id"] == job_id:
                            self.job["state"] = "finished"
                    self.operation_lock.release()

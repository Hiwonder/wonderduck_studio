"""Manage loaded robotd models without replacing files in use."""

import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from urllib.parse import quote

from app.system.runtime_config import write_setting


MODEL_NAMES = {
    "walk": "行走", "velstand": "行走与站立", "stand": "站立", "sitstand": "坐立", "ground_pick": "地面拾取",
    "kick_left": "左踢", "kick_right": "右踢", "roulade": "翻滚", "headstand": "倒立",
}
POLICY_ENTRYPOINTS = {
    "walk": "velocity.onnx", "stand": "standing.onnx", "velstand": "velstand.onnx",
    "sitstand": "sitstand.onnx", "ground_pick": "ground_pick.onnx",
    "kick_left": "ball_kick_left.onnx", "kick_right": "ball_kick_right.onnx",
    "roulade": "roulade.onnx", "headstand": "headstand.onnx",
}
CHUNK_SIZE = 1024 * 1024
RPC_TIMEOUT = 5
OPERATION_TIMEOUT = 120
CUSTOM_MODEL_ID = re.compile(r"custom_[0-9a-f]{32}")
MODEL_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_UNSET = object()


class ModelUncertainError(RuntimeError):
    """A submitted operation may still take effect; retain its files."""


def _sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _stream_details(source):
    digest = hashlib.sha256()
    before = os.fstat(source.fileno())
    if not stat.S_ISREG(before.st_mode):
        raise OSError("模型路径不是普通文件")
    while chunk := source.read(CHUNK_SIZE):
        digest.update(chunk)
    after = os.fstat(source.fileno())
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise OSError("模型文件读取期间发生变化")
    return digest.hexdigest(), after.st_size


def _file_details(path):
    with path.open("rb") as source:
        return _stream_details(source)


def _component(slot):
    encoded = quote(slot, safe="")
    return encoded if len(encoded) <= 200 else "id-" + hashlib.sha256(slot.encode()).hexdigest()


def _filename(name):
    if (not isinstance(name, str) or not name or name.strip() != name
            or name in (".", "..") or "/" in name or "\\" in name
            or any(unicodedata.category(char).startswith("C") for char in name)
            or len(os.fsencode(name)) > 255 or not name.lower().endswith(".onnx")):
        raise ValueError("模型文件名无效")
    return name


class ModelManager:
    def __init__(self, root, query):
        self.root = Path(root).resolve()
        self.policies = self.root / "policies"
        self.current = self.root / "model-current"
        self.versions_path = self.current / ".model-versions.json"
        self.pending = self.root / "model-pending"
        self.pending_index = self.pending / "index.json"
        self.defaults = self.root / "model-defaults"
        self.query = query
        self.lock = threading.Lock()
        self.pending_lock = threading.Lock()

    def _read_versions(self):
        try:
            with self.versions_path.open("r", encoding="utf-8") as source:
                data = json.load(source)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, UnicodeError) as error:
            logging.warning("无法读取模型版本记录：%s", error)
            return {}
        if not isinstance(data, dict):
            logging.warning("模型版本记录格式无效")
            return {}
        return {slot: {"version": entry["version"], "sha256": entry["sha256"]} for slot, entry in data.items()
                if isinstance(slot, str) and isinstance(entry, dict)
                and isinstance(entry.get("version"), str) and MODEL_VERSION.fullmatch(entry["version"])
                and isinstance(entry.get("sha256"), str) and SHA256.fullmatch(entry["sha256"])}

    def model_versions(self, models):
        """Return known versions only for the models currently loaded by robotd."""
        versions = self._read_versions()
        return {model["id"]: versions[model["id"]] for model in models
                if model.get("path") and model["id"] in versions
                and versions[model["id"]]["sha256"] == model["sha256"]}

    @contextmanager
    def _version_operation(self):
        self.current.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.current / ".model-versions.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def _set_version(self, slot, version=None, sha256=None):
        versions = self._read_versions()
        before = versions.get(slot)
        if version is None:
            versions.pop(slot, None)
        else:
            versions[slot] = {"version": version, "sha256": sha256}
        if versions.get(slot) != before:
            write_setting(self.versions_path, versions)

    def record_model_version(self, slot, sha256, version):
        """Record a verified online version for the model already loaded in a slot."""
        if not isinstance(slot, str) or not slot or not isinstance(sha256, str) or not SHA256.fullmatch(sha256):
            raise ValueError("模型摘要无效")
        if not isinstance(version, str) or not MODEL_VERSION.fullmatch(version):
            raise ValueError("模型版本无效")
        with self.lock, self._version_operation():
            enabled, models = self._loaded()
            model = self._lookup(slot, models)
            if not enabled or not model["path"] or model["sha256"] != sha256:
                raise ValueError("已加载模型发生变化，请重新检测更新")
            if _file_details(Path(model["path"]))[0] != sha256:
                raise ValueError("模型文件与已加载内容不一致")
            current = self.model_versions([model]).get(slot)
            if current and tuple(map(int, current["version"].split("."))) > tuple(map(int, version.split("."))):
                return current
            self._set_version(slot, version, sha256)
            return {"version": version, "sha256": sha256}

    def _apply_clearing_version(self, old, candidate, sha, before_apply):
        slot = old["id"]
        previous = self.model_versions([old]).get(slot)
        try:
            self._set_version(slot)
        except OSError:
            if candidate is not None:
                self._remove_candidate(candidate)
            raise
        try:
            return self._apply_candidate(old, candidate, sha, before_apply)
        except ModelUncertainError:
            raise
        except Exception:
            if previous:
                try:
                    _, models = self._loaded()
                    current = self._lookup(slot, models)
                    if (current["sha256"] == old["sha256"] and current["path"]
                            and _file_details(Path(current["path"]))[0] == old["sha256"]):
                        self._set_version(slot, previous["version"], previous["sha256"])
                except (OSError, ValueError, KeyError, TypeError) as error:
                    logging.warning("无法恢复槽位 %s 的模型版本记录：%s", slot, error)
            raise

    def _rpc(self, method, params):
        response = self.query(((method, params),), timeout=RPC_TIMEOUT)
        return response[method]

    def _loaded(self, result=None):
        if result is None:
            result = self._rpc("robot.managedModels", {})
        if type(result.get("enabled")) is not bool or not isinstance(result.get("models"), list):
            raise ValueError("robotd 模型列表格式无效")
        models = result["models"]
        seen = set()
        for model in models:
            if not isinstance(model, dict):
                raise ValueError("robotd 模型信息格式无效")
            slot, path, sha = model.get("id"), model.get("path"), model.get("sha256")
            if (not isinstance(slot, str) or not slot or slot in seen or not isinstance(path, str)
                    or not Path(path).is_absolute() or not isinstance(sha, str)
                    or re.fullmatch(r"[0-9a-f]{64}", sha) is None
                    or type(model.get("active")) is not bool):
                raise ValueError("robotd 模型信息格式无效")
            seen.add(slot)
        empty_slots = result.get("empty_slots", [])
        if empty_slots not in ([], ["velstand"]) or any(slot in seen for slot in empty_slots):
            raise ValueError("robotd 空模型槽位格式无效")
        empty_models = [dict(id=slot, path="", sha256="", active=False) for slot in empty_slots]
        return result["enabled"], models + empty_models

    def _lookup(self, slot, models, *, allow_new_custom=False):
        if not isinstance(slot, str) or not slot:
            raise ValueError("模型选项无效")
        model = next((item for item in models if item["id"] == slot), None)
        if model is None and allow_new_custom and CUSTOM_MODEL_ID.fullmatch(slot):
            return dict(id=slot, path="", sha256="", active=False)
        if model is None:
            raise ValueError("该模型当前未加载")
        return model

    def _known_name(self, model):
        path = Path(model["path"])
        if path.parent == self.policies and path.is_symlink():
            try:
                path = path.resolve(strict=True)
            except (OSError, RuntimeError):
                return None
        if path.name == "model.onnx":
            try:
                relative = path.relative_to(self.current)
            except ValueError:
                return None
            prefix = f"{_component(model['id'])}-named-"
            if (len(relative.parts) != 2 or not relative.parts[0].startswith(prefix)
                    or re.fullmatch(r"[0-9a-f]{32}", relative.parts[0][len(prefix):]) is None):
                return None
        try:
            return _filename(path.name)
        except ValueError:
            return None

    def _describe(self, model):
        slot, sha = model["id"], model["sha256"]
        default_path = self.defaults / f"{_component(slot)}.onnx"
        size, error = None, None
        default_sha, default_size, default_error = None, None, None
        loaded = bool(model["path"])
        if loaded:
            try:
                file_sha, size = _file_details(Path(model["path"]))
                if file_sha != sha:
                    size = None
                    error = "模型文件与已加载内容不一致"
            except OSError as exc:
                error = f"无法读取已加载模型文件：{exc}"
        if slot != "velstand" and not CUSTOM_MODEL_ID.fullmatch(slot):
            try:
                default_sha, default_size = _file_details(default_path)
            except FileNotFoundError:
                default_error = "未配置默认模型"
            except OSError as exc:
                default_error = f"无法读取默认模型：{exc}"
        slot_name = MODEL_NAMES.get(slot, slot)
        original_name = self._known_name(model) if loaded else None
        entrypoint = self._current_entrypoint(model) if loaded and error is None else None
        version = self.model_versions([model]).get(slot) if loaded and error is None else None
        is_default = not loaded if slot == "velstand" else (sha == default_sha if default_sha else None)
        return dict(id=slot, name=original_name or slot_name, original_name=original_name, path=model["path"], loaded=loaded,
                    active=model["active"], sha256=sha, size=size, error=error, policy_entrypoint=entrypoint,
                    model_version=version["version"] if version else None,
                    deletable=loaded and CUSTOM_MODEL_ID.fullmatch(slot) is not None,
                    default_path=str(default_path) if default_sha else None,
                    default_name=slot_name if default_sha else None,
                    default_sha256=default_sha, default_size=default_size, default_error=default_error,
                    is_default=is_default)

    def list_models(self, *, finish_deletions=False):
        pending = self._read_pending()
        # Only Studio owns the queue. The standalone receiver also reads this
        # listing from another process and must never mutate Studio's index.
        reconcile = finish_deletions and any("deleting_sha256" in entry for entry in pending.values())
        locked = reconcile and self.pending_lock.acquire(blocking=False)
        try:
            result = self._rpc("robot.managedModels", {})
            enabled, models = self._loaded(result)
            if locked and enabled and result.get("supports_custom_models") is True:
                live = {model["id"] for model in models}
                pending = self._read_pending()
                for slot, entry in list(pending.items()):
                    if "deleting_sha256" in entry and slot not in live:
                        try:
                            self._save_pending(pending, slot)
                        except OSError as error:
                            logging.warning("无法清理槽位 %s 的暂存模型：%s", slot, error)
        finally:
            if locked:
                self.pending_lock.release()
        return dict(enabled=enabled, models=[self._describe(model) for model in models],
                    pending=self.list_pending(), supports_custom_models=result.get("supports_custom_models") is True)

    @contextmanager
    def open_loaded_model(self, slot, expected_sha256):
        _, models = self._loaded()
        model = self._lookup(slot, models)
        if not model["path"]:
            raise ValueError("该模型当前未加载")
        if model["sha256"] != expected_sha256:
            raise ValueError("模型已变化，请刷新后重试")
        path = Path(model["path"])
        name = self._known_name(model) or f"{_component(slot)}.onnx"
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as source:
            digest, size = _stream_details(source)
            if digest != expected_sha256 or size <= 0:
                raise ValueError("模型文件与已加载内容不一致")
            source.seek(0)
            yield source, name, size

    def custom_models(self):
        _, models = self._loaded()
        return [{"id": model["id"], "name": self._known_name(model) or model["id"]}
                for model in models if model["path"] and CUSTOM_MODEL_ID.fullmatch(model["id"])]

    def list_pending(self):
        return [self._pending_summary(slot, entry) for slot, entry in self._read_pending().items()
                if "deleting_sha256" not in entry]

    def _read_pending(self):
        try:
            return json.loads(self.pending_index.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    @staticmethod
    def _pending_summary(slot, entry):
        return dict(id=slot, name=entry["name"], sha256=entry["sha256"], size=entry["size"])

    def _pending_path(self, slot, entry):
        folder = entry["directory"]
        if re.fullmatch(re.escape(_component(slot)) + r"-named-[0-9a-f]{32}", folder) is None:
            raise ValueError("待更新模型目录无效")
        return self.pending / folder / _filename(entry["name"])

    @contextmanager
    def _pending_operation(self):
        if not self.pending_lock.acquire(blocking=False):
            raise ValueError("待更新模型正在处理，请稍后重试")
        try:
            yield
        finally:
            self.pending_lock.release()

    def _save_pending(self, pending, slot, entry=None):
        old = pending.get(slot)
        if entry is None:
            del pending[slot]
        else:
            pending[slot] = entry
        write_setting(self.pending_index, pending)
        if old is not None:
            try:
                self._remove_candidate(self._pending_path(slot, old))
            except (OSError, ValueError):
                logging.warning("无法清理槽位 %s 的暂存模型", slot, exc_info=True)

    def stage(self, slot, source, length, filename, expected_sha256=None, *, verify_source=None):
        if not isinstance(slot, str) or not slot:
            raise ValueError("模型选项无效")
        if type(length) is not int or length <= 0:
            raise ValueError("模型文件为空")
        filename = _filename(filename)
        if expected_sha256 is not None and (
                not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)):
            raise ValueError("模型 SHA-256 无效")
        with self._pending_operation():
            if slot not in POLICY_ENTRYPOINTS:
                result = self._rpc("robot.managedModels", {})
                enabled, models = self._loaded(result)
                if not enabled:
                    raise ValueError("实机未启用策略模型")
                if slot == "custom":
                    if result.get("supports_custom_models") is not True:
                        raise ValueError("当前控制服务不支持自定义模型")
                    slot = "custom_" + hashlib.sha256(filename.encode("utf-8")).hexdigest()[:32]
                else:
                    self._lookup(slot, models)
            pending = self._read_pending()
            candidate, sha = self._stage(slot, source, length, filename, root=self.pending)
            try:
                if expected_sha256 is not None and sha != expected_sha256:
                    raise ValueError("上传的模型 SHA-256 与本机文件不一致")
                if verify_source is not None:
                    verify_source()
            except BaseException:
                self._remove_candidate(candidate)
                raise
            entry = dict(name=filename, directory=candidate.parent.name, sha256=sha, size=length)
            try:
                self._save_pending(pending, slot, entry)
            except OSError:
                # A directory fsync can fail after the index has already been replaced.
                if self._read_pending().get(slot) != entry:
                    self._remove_candidate(candidate)
                raise
            return dict(status="staged", model=self._pending_summary(slot, entry))

    def discard_pending(self, slot, expected_sha256):
        if not isinstance(slot, str) or not isinstance(expected_sha256, str):
            raise ValueError("待更新列表已变化，请刷新后重试")
        with self._pending_operation():
            pending = self._read_pending()
            entry = pending.get(slot)
            if entry is None or "deleting_sha256" in entry or entry["sha256"] != expected_sha256:
                raise ValueError("待更新列表已变化，请刷新后重试")
            self._save_pending(pending, slot)
            return dict(id=slot, status="discarded")

    def apply_pending(self, expected, model_operation):
        with self._pending_operation():
            pending = self._read_pending()
            visible = {slot: entry for slot, entry in pending.items() if "deleting_sha256" not in entry}
            if not visible:
                raise ValueError("没有待应用的模型")
            if expected != {slot: entry["sha256"] for slot, entry in visible.items()}:
                raise ValueError("待更新列表已变化，请刷新后重试")
            report = self._rpc("robot.managedModels", {})
            enabled, models = self._loaded(report)
            allow_custom = report.get("supports_custom_models") is True
            items = {}
            for slot, entry in visible.items():
                try:
                    if not enabled:
                        raise ValueError("实机未启用策略模型")
                    self._lookup(slot, models, allow_new_custom=allow_custom)
                    if _file_details(self._pending_path(slot, entry)) != (entry["sha256"], entry["size"]):
                        raise ValueError(f"槽位 {slot} 的暂存文件校验失败，请重新上传")
                except (OSError, ValueError) as error:
                    items[slot] = dict(id=slot, status="failed", error=str(error))
            ready = [slot for slot in visible if slot not in items]
            policy_restarted = None
            if ready:
                with model_operation() as (before_apply, policy_restarted):
                    for slot in ready:
                        entry = visible[slot]
                        before_apply()
                        try:
                            with self._pending_path(slot, entry).open("rb") as source:
                                result = self.apply(slot, source, entry["size"], entry["name"],
                                                    before_apply=before_apply, expected_sha256=entry["sha256"],
                                                    allow_new_custom=allow_custom)
                        except ValueError as error:
                            items[slot] = dict(id=slot, status="failed", error=str(error))
                        else:
                            self._save_pending(pending, slot)
                            items[slot] = dict(id=slot, status=result["status"])
            return dict(items=[items[slot] for slot in visible], policy_restarted=policy_restarted)

    @contextmanager
    def open_device_model(self, path):
        if not isinstance(path, str) or not path.strip():
            raise ValueError("请选择实机模型文件")
        path = self.root / path
        filename = _filename(path.name)
        home = self.root.parent
        try:
            relative = path.resolve(strict=True).relative_to(home)
        except (OSError, RuntimeError, ValueError) as error:
            raise ValueError("请选择实机用户目录中的 ONNX 文件") from error

        # Resolve links within the device user's directory, then open each
        # component without following links that may have been replaced.
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        folder = os.open(home, flags)
        try:
            for parent in relative.parts[:-1]:
                child = os.open(parent, flags, dir_fd=folder)
                os.close(folder)
                folder = child
            descriptor = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        except OSError as error:
            raise ValueError("无法读取实机模型文件") from error
        finally:
            os.close(folder)

        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode) or before.st_size <= 0:
                raise ValueError("请选择非空的实机 ONNX 文件")
            source = os.fdopen(descriptor, "rb")
        except BaseException:
            os.close(descriptor)
            raise

        with source:
            def verify_source():
                after = os.fstat(source.fileno())
                if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                        after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                    raise ValueError("模型文件读取期间发生变化")

            yield source, filename, before.st_size, verify_source

    def _stage(self, slot, source, length=None, filename=None, *, root=None):
        if filename is not None:
            filename = _filename(filename)
        root = self.current if root is None else root
        root.mkdir(parents=True, exist_ok=True)
        marker = "-named" if filename is not None else ""
        directory = root / f"{_component(slot)}{marker}-{uuid.uuid4().hex}"
        directory.mkdir()
        path = directory / (filename or "model.onnx")
        digest = hashlib.sha256()
        remaining = length
        try:
            with path.open("xb") as target:
                while remaining is None or remaining:
                    chunk = source.read(CHUNK_SIZE if remaining is None else min(CHUNK_SIZE, remaining))
                    if not chunk:
                        if remaining:
                            raise ValueError("模型上传中断，请重新选择文件")
                        break
                    target.write(chunk)
                    digest.update(chunk)
                    if remaining is not None:
                        remaining -= len(chunk)
                target.flush()
                os.fchmod(target.fileno(), 0o444)
                os.fsync(target.fileno())
            directory.chmod(0o555)
            _sync_directory(directory)
            _sync_directory(root)
            return path, digest.hexdigest()
        except BaseException:
            self._remove_candidate(path)
            raise

    @staticmethod
    def _remove_candidate(path):
        path.parent.chmod(0o755)
        path.unlink(missing_ok=True)
        path.parent.rmdir()

    def _discard_superseded(self, old, referenced_paths):
        """Remove a verified managed file only after a successful, confirmed swap."""
        path = Path(old["path"])
        try:
            relative = path.relative_to(self.current)
        except ValueError:
            return
        try:
            if len(relative.parts) != 2 or self.current.is_symlink() or path.parent.is_symlink() or path.is_symlink():
                return
            prefix = _component(old["id"])
            folder = relative.parts[0]
            if folder != f"{prefix}-initial" and re.fullmatch(
                    re.escape(prefix) + r"-(?:named-)?[0-9a-f]{32}", folder) is None:
                return
            entrypoints = self.policies.glob("*.onnx")
            if any(Path(item).resolve() == path.resolve() for item in (*referenced_paths, *entrypoints)):
                return
            if list(path.parent.iterdir()) != [path] or _file_details(path)[0] != old["sha256"]:
                return
            self._remove_candidate(path)
            _sync_directory(self.current)
        except (OSError, ValueError, RuntimeError) as error:
            # The new model is already committed. Keep an unremovable old file
            # rather than falsely reporting that the model update failed.
            logging.getLogger(__name__).warning("无法清理旧模型 %s: %s", path, error)

    def _current_entrypoint(self, model):
        name = POLICY_ENTRYPOINTS.get(model["id"])
        if name is None:
            return None
        entrypoint = self.policies / name
        try:
            if entrypoint.resolve(strict=True) == Path(model["path"]).resolve(strict=True):
                return str(entrypoint)
        except (OSError, RuntimeError):
            pass
        return None

    def _preserve_legacy_policy(self, entrypoint, slot, current_sha):
        old_sha, _ = _file_details(entrypoint)
        if old_sha == current_sha:
            return
        try:
            default_sha, _ = _file_details(self.defaults / f"{_component(slot)}.onnx")
        except FileNotFoundError:
            default_sha = None
        if old_sha == default_sha:
            return
        history = self.root / "model-history"
        history.mkdir(exist_ok=True)
        if history.is_symlink():
            raise ValueError("模型历史目录不能是符号链接")
        saved = history / f"{old_sha}-{entrypoint.name}"
        try:
            os.link(entrypoint, saved, follow_symlinks=False)
        except FileExistsError:
            if saved.is_symlink() or _file_details(saved)[0] != old_sha:
                raise ValueError(f"固定入口的旧文件无法保留：{saved}")
        _sync_directory(history)
        _sync_directory(self.root)

    def _sync_policy_entrypoint(self, model, references):
        slot, sha = model["id"], model["sha256"]
        entrypoint = self.policies / POLICY_ENTRYPOINTS[slot]
        source = Path(model["path"]).resolve(strict=True) if model["path"] else None
        if source is not None:
            if _file_details(source)[0] != sha:
                raise ValueError("固定入口的模型与已应用的摘要不一致")
            if self._current_entrypoint(model) is not None:
                return
        try:
            info = entrypoint.lstat()
        except FileNotFoundError:
            info = None
        if entrypoint in references:
            raise ValueError("固定入口正在作为其他槽位的加载路径")
        if info is not None:
            if stat.S_ISREG(info.st_mode):
                self._preserve_legacy_policy(entrypoint, slot, sha)
            elif not stat.S_ISLNK(info.st_mode):
                raise ValueError("固定入口不是模型文件或符号链接")
        if source is None:
            if info is not None:
                entrypoint.unlink()
                _sync_directory(self.policies)
            return
        temporary = self.policies / f".model-link-{uuid.uuid4().hex}"
        temporary.symlink_to(os.path.relpath(source, self.policies))
        try:
            os.replace(temporary, entrypoint)
        finally:
            temporary.unlink(missing_ok=True)
        _sync_directory(self.policies)

    def sync_policy_entrypoints(self, *, models=None, slot=None):
        """Publish fixed paths using a verified model snapshot, under a shared directory lock."""
        self.policies.mkdir(exist_ok=True)
        descriptor = os.open(self.policies, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            if models is None:
                _, models = self._loaded()
            references = {Path(model["path"]) for model in models if model["path"]}
            results = {}
            for model in models:
                model_id = model["id"]
                if model_id not in POLICY_ENTRYPOINTS or (slot is not None and model_id != slot):
                    continue
                try:
                    self._sync_policy_entrypoint(model, references)
                except (OSError, ValueError, RuntimeError) as error:
                    logging.warning("无法同步槽位 %s 的固定入口：%s", model_id, error)
                    results[model_id] = False
                else:
                    results[model_id] = True
            return results
        finally:
            os.close(descriptor)

    def _refresh_policy_entrypoint(self, slot, *, models=None):
        if slot in POLICY_ENTRYPOINTS:
            try:
                self.sync_policy_entrypoints(models=models, slot=slot)
            except (OSError, ValueError, KeyError, TypeError) as error:
                logging.warning("无法读取槽位 %s 来同步固定入口：%s", slot, error)

    def initialize_policy_entrypoints(self, stop):
        # Studio may be ready to serve before robotd has finished loading its policies.
        deadline = time.monotonic() + 30
        error = None
        while not stop.is_set() and time.monotonic() < deadline:
            try:
                results = self.sync_policy_entrypoints()
                if results and all(results.values()):
                    return
                error = None
            except (OSError, ValueError, KeyError, TypeError) as exc:
                error = exc
            stop.wait(1)
        if error is not None and not stop.is_set():
            logging.warning("启动时无法同步固定模型入口：%s", error)

    def apply(self, slot, source, length, filename=None, before_apply=None, *, expected_sha256=None,
              expected_current_sha256=None, expected_current_version=_UNSET,
              allow_new_custom=False, model_version=None, allow_version_downgrade=False):
        if type(length) is not int or length <= 0:
            raise ValueError("模型文件为空")
        if model_version is not None and (not isinstance(model_version, str) or not MODEL_VERSION.fullmatch(model_version)):
            raise ValueError("模型版本无效")
        if filename is not None:
            filename = _filename(filename)
        with self.lock, self._version_operation():
            _, models = self._loaded()
            old = self._lookup(slot, models, allow_new_custom=allow_new_custom)
            if expected_current_sha256 is not None and old["sha256"] != expected_current_sha256:
                raise ValueError("当前模型已变化，请重新检测更新")
            recorded = self.model_versions([old]).get(slot)
            current_version = recorded["version"] if recorded else None
            if expected_current_version is not _UNSET and current_version != expected_current_version:
                raise ValueError("当前模型版本已变化，请重新检测更新")
            if (not allow_version_downgrade and model_version is not None and current_version is not None
                    and tuple(map(int, model_version.split("."))) < tuple(map(int, current_version.split(".")))):
                raise ValueError("在线模型版本低于当前版本")
            candidate, sha = self._stage(slot, source, length, filename)
            if expected_sha256 is not None and sha != expected_sha256:
                self._remove_candidate(candidate)
                raise ValueError("暂存模型文件发生变化，请重新上传")
            if before_apply is not None:
                try:
                    before_apply()
                except BaseException:
                    self._remove_candidate(candidate)
                    raise
            result = self._apply_clearing_version(old, candidate, sha, before_apply)
            if model_version is not None:
                try:
                    _, current = self._loaded()
                    model = self._lookup(slot, current)
                    if model["sha256"] != sha or _file_details(Path(model["path"]))[0] != sha:
                        raise ValueError("已加载模型发生变化")
                    self._set_version(slot, model_version, sha)
                except (OSError, ValueError, KeyError, TypeError) as error:
                    raise ModelUncertainError(f"模型已应用，但无法确认或保存模型版本：{error}") from error
                result["model"]["model_version"] = model_version
            return result

    def restore(self, slot, before_apply=None):
        with self.lock, self._version_operation():
            _, models = self._loaded()
            old = self._lookup(slot, models)
            return self._restore(old, before_apply)

    def delete(self, slot, expected_sha256, model_operation):
        if not isinstance(slot, str) or not CUSTOM_MODEL_ID.fullmatch(slot):
            raise ValueError("只能删除自定义模型")
        if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
            raise ValueError("模型 SHA-256 无效")
        with self._pending_operation():
            pending = self._read_pending()
            replacement = pending.get(slot)
            with self.lock, self._version_operation():
                _, models = self._loaded()
                old = next((model for model in models if model["id"] == slot), None)
                if old is None:
                    # Only finish cleanup for this deletion. A later, explicitly
                    # staged custom model with the same name belongs to its uploader.
                    if replacement and replacement.get("deleting_sha256") == expected_sha256:
                        self._save_pending(pending, slot)
                    return dict(id=slot, status="deleted", policy_restarted=None)
                if old["sha256"] != expected_sha256:
                    raise ValueError("模型已变化，请刷新后重试")
                with model_operation() as (before_apply, policy_restarted):
                    if replacement is not None:
                        # Persist the exclusion before the RPC can remove the slot.
                        # A lost response or failed cleanup must never recreate it.
                        pending[slot] = {**replacement, "deleting_sha256": expected_sha256}
                        write_setting(self.pending_index, pending)
                    try:
                        result = self._apply_clearing_version(old, None, "", before_apply)
                    except ValueError:
                        # The controller definitively rejected this attempt.
                        if replacement is not None:
                            pending[slot] = {k: v for k, v in replacement.items() if k != "deleting_sha256"}
                            write_setting(self.pending_index, pending)
                        raise
                    if replacement is not None:
                        self._save_pending(pending, slot)
            return {**result, "policy_restarted": policy_restarted}

    def restore_all(self, before_apply):
        with self.lock, self._version_operation():
            _, models = self._loaded()
            models = [model for model in models if not CUSTOM_MODEL_ID.fullmatch(model["id"])]
            if not models:
                raise ValueError("没有可恢复的模型槽位")
            items = []
            for model in models:
                before_apply()
                slot = model["id"]
                try:
                    result = self._restore(model, before_apply)
                except ValueError as error:
                    items.append(dict(id=slot, status="failed", error=str(error)))
                else:
                    items.append(dict(id=slot, status=result["status"]))
            return items

    def _restore(self, old, before_apply):
        slot = old["id"]
        if slot == "velstand":
            return self._apply_clearing_version(old, None, "", before_apply)
        path = self.defaults / f"{_component(slot)}.onnx"
        try:
            with path.open("rb") as source:
                before = os.fstat(source.fileno())
                candidate, sha = self._stage(slot, source)
                after = os.fstat(source.fileno())
        except FileNotFoundError as exc:
            raise ValueError("未配置默认模型") from exc
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            self._remove_candidate(candidate)
            raise ValueError("默认模型读取期间发生变化，请重试")
        if before_apply is not None:
            try:
                before_apply()
            except BaseException:
                self._remove_candidate(candidate)
                raise
        return self._apply_clearing_version(old, candidate, sha, before_apply)

    def _apply_candidate(self, old, candidate, sha, before_apply=None):
        deleting = candidate is None and CUSTOM_MODEL_ID.fullmatch(old["id"]) is not None

        def discard_candidate():
            if candidate is not None:
                self._remove_candidate(candidate)

        if sha == old["sha256"]:
            discard_candidate()
            model = self._describe(old)
            if model["error"]:
                raise ValueError(f"{model['error']}，无法确认重启后使用的模型")
            self._refresh_policy_entrypoint(old["id"])
            model["policy_entrypoint"] = self._current_entrypoint(old) if old["path"] else None
            return dict(status="unchanged", model=model)
        try:
            if candidate is not None and old["path"] and _file_details(Path(old["path"]))[0] != old["sha256"]:
                raise ValueError("当前模型文件与已加载内容不一致")
        except BaseException:
            discard_candidate()
            raise
        if before_apply is not None:
            try:
                before_apply()
            except BaseException:
                discard_candidate()
                raise
        try:
            reply = self._rpc("robot.applyModel", {"id": old["id"], "path": str(candidate) if candidate is not None else "none",
                                                   "expected_sha256": old["sha256"],
                                                   "candidate_sha256": sha})
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ModelUncertainError("模型请求连接中断，请刷新模型列表确认") from exc
        if reply.get("accepted") is False:
            discard_candidate()
            raise ValueError(f"robotd 拒绝更新模型：{reply.get('reason') or '未知原因'}")
        operation_id = reply.get("operation_id")
        if reply.get("accepted") is not True or not isinstance(operation_id, str) or not operation_id:
            raise ModelUncertainError("robotd 未返回有效的操作编号，请刷新模型列表确认")
        deadline = time.monotonic() + OPERATION_TIMEOUT
        while True:
            try:
                status = self._rpc("robot.modelUpdateStatus", {"operation_id": operation_id})
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise ModelUncertainError("模型更新状态不可用，请刷新模型列表确认") from exc
            if status.get("operation_id") != operation_id:
                raise ModelUncertainError("模型更新状态不匹配，请刷新模型列表确认")
            state = status.get("state")
            if state == "failed":
                discard_candidate()
                raise ValueError(f"模型校验或更新失败：{status.get('error') or '未知原因'}")
            if state == "uncertain":
                raise ModelUncertainError(f"模型更新结果未知：{status.get('error') or '请刷新模型列表确认'}")
            if state in ("applied", "unchanged"):
                break
            if state != "pending" or time.monotonic() >= deadline:
                raise ModelUncertainError("模型更新尚未确认，请刷新模型列表确认")
            time.sleep(.25)
        try:
            _, models = self._loaded()
            if deleting:
                if state != "applied" or any(model["id"] == old["id"] for model in models):
                    raise ValueError("模型仍在已加载列表中")
            else:
                current = self._lookup(old["id"], models)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ModelUncertainError("模型更新后无法读取当前状态，请刷新模型列表确认") from exc
        if deleting:
            references = [model["path"] for model in models if model["path"]]
            self._discard_superseded(old, references)
            return dict(status="deleted", id=old["id"])
        candidate_path = str(candidate) if candidate is not None else ""
        if current["sha256"] != sha or (state == "applied" and current["path"] != candidate_path):
            raise ModelUncertainError("模型更新后的状态不匹配，请刷新模型列表确认")
        if state == "unchanged":
            if candidate is not None and current["path"] == candidate_path:
                raise ModelUncertainError("模型路径状态不匹配，请刷新模型列表确认")
            discard_candidate()
        self._refresh_policy_entrypoint(current["id"])
        description = self._describe(current)
        if description["error"]:
            raise ModelUncertainError(f"模型已加载，但{description['error']}；请检查后重试")
        if state == "applied" and old["path"]:
            references = [model["path"] for model in models if model["path"]]
            self._discard_superseded(old, references)
        return dict(status=state, model=description)

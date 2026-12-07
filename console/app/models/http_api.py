"""Studio model endpoints shared by the browser and command-line deployer."""

from urllib.parse import parse_qs, urlsplit


class ModelAPI:
    def __init__(self, server, workspace):
        if (not getattr(server, "studio", False) or server.controller.demo
                or getattr(server.controller, "readonly", False)):
            raise PermissionError("当前服务不提供模型管理")
        if workspace != "models":
            raise PermissionError("请先打开模型管理")
        self.manager = getattr(server, "model_manager", None)
        if self.manager is None:
            raise RuntimeError("当前服务未配置模型管理")
        self.updater = getattr(server, "online_model_updater", None)

    def online_updater(self):
        if self.updater is None:
            raise RuntimeError("当前服务未配置在线模型更新")
        return self.updater

    def manual_operation(self):
        return self.online_updater().manual_operation()

    def models(self):
        return self.manager.list_models(finish_deletions=True)

    def pending(self):
        return {"pending": self.manager.list_pending()}

    def online_status(self):
        return {**self.online_updater().status(), **self.pending()}

    def open_export(self, path):
        query = parse_qs(urlsplit(path).query)
        return self.manager.open_loaded_model(query.get("slot", [""])[0], query.get("sha256", [""])[0])

    def upload(self, request, path, body, length):
        content_type = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/octet-stream":
            raise ValueError("请选择模型文件")
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True)
        slots, names = query.get("slot", []), query.get("name", [])
        if len(slots) != 1:
            raise ValueError("模型选项无效")
        if len(names) > 1:
            raise ValueError("模型文件名无效")
        name = names[0] if names else None
        previous_timeout = request.connection.gettimeout()
        request.connection.settimeout(60)
        try:
            if path == "/api/models/stage":
                return self.manager.stage(slots[0], body, length, name, request.headers.get("X-Model-SHA256"))
            if path == "/api/models/import":
                return self.apply(slots[0], body, length, name,
                                  expected_sha256=request.headers.get("X-Model-SHA256"),
                                  model_version=request.headers.get("X-Model-Version") or None,
                                  allow_new_custom=True, allow_version_downgrade=True)
            return self.apply(slots[0], body, length, name)
        finally:
            request.connection.settimeout(previous_timeout)

    def apply(self, slot, source, size, name, verify_source=None, *, expected_sha256=None,
              model_version=None, allow_new_custom=False, allow_version_downgrade=False):
        with self.manual_operation() as (before_apply, policy_restarted):
            def verify():
                if verify_source is not None:
                    verify_source()
                before_apply()

            result = self.manager.apply(slot, source, size, name, before_apply=verify,
                                        expected_sha256=expected_sha256, model_version=model_version,
                                        allow_new_custom=allow_new_custom,
                                        allow_version_downgrade=allow_version_downgrade)
        return {**result, "policy_restarted": policy_restarted}

    def apply_device(self, command):
        with self.manager.open_device_model(command.get("path")) as (source, name, size, verify):
            return self.apply(command.get("slot"), source, size, name, verify)

    def stage_device(self, command):
        with self.manager.open_device_model(command.get("path")) as (source, name, size, verify):
            return self.manager.stage(command.get("slot"), source, size, name, verify_source=verify)

    def delete(self, command):
        return self.manager.delete(command.get("slot"), command.get("sha256"), self.manual_operation)

    def restore(self, command):
        with self.manual_operation() as (before_apply, policy_restarted):
            result = self.manager.restore(command.get("slot"), before_apply=before_apply)
        return {**result, "policy_restarted": policy_restarted}

    def restore_all(self, command):
        with self.manual_operation() as (before_apply, policy_restarted):
            items = self.manager.restore_all(before_apply)
        return {"items": items, "policy_restarted": policy_restarted}

    def apply_pending(self, command):
        return self.manager.apply_pending(command.get("pending"), self.manual_operation)

    def discard_pending(self, command):
        return self.manager.discard_pending(command.get("slot"), command.get("sha256"))

    def online_start(self, command):
        updater = self.online_updater()
        if "selection" in command and command["selection"] is None:
            raise ValueError("请选择可更新的模型")
        # Older clients send a URL. Both operations use the source configured on the device.
        return updater.start(selection=command.get("selection"))

    def online_check(self, command):
        return self.online_updater().preview()


GET_ROUTES = {
    "/api/models": ModelAPI.models,
    "/api/models/pending": ModelAPI.pending,
    "/api/models/online": ModelAPI.online_status,
}
UPLOAD_ROUTES = ("/api/models/apply", "/api/models/stage", "/api/models/import")
POST_ROUTES = {
    "/api/models/apply-device": ModelAPI.apply_device,
    "/api/models/stage-device": ModelAPI.stage_device,
    "/api/models/delete": ModelAPI.delete,
    "/api/models/restore": ModelAPI.restore,
    "/api/models/restore-all": ModelAPI.restore_all,
    "/api/models/apply-pending": ModelAPI.apply_pending,
    "/api/models/discard-pending": ModelAPI.discard_pending,
    "/api/models/online": ModelAPI.online_start,
    "/api/models/online/check": ModelAPI.online_check,
}

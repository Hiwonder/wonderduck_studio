# WonderDuck Studio

[English](README.md) | 简体中文

Studio 是 WonderDuck 的网页控制台，提供运动控制、设备状态、动作编辑、校准和模型管理。机器人启动后，在浏览器访问 `http://设备IP:8090`。

设备的更新与部署方法见 WonderDuck 主仓库的 README：[GitHub](https://github.com/Hiwonder/wonderduck) | [Gitee](https://gitee.com/hiwonder_official/wonderduck)。请在可信的局域网中使用控制台。

## Studio 语言接口

App 可调用 `GET /api/language` 读取设备保存的 Studio 语言。请求无需会话头。响应包含 `language`（`zh` 或 `en`）和 `configured`。首次使用时，默认返回 `{"language":"zh","configured":false}`。在 Studio 切换语言后，接口返回保存的新设置，重启后仍可读取。相同的数据也在 `GET /api/info` 的 `studio_language` 字段中提供。

网页通过 `POST /api/language` 保存语言，请求体为 `{"language":"en"}`。写入需要 `X-Console-Token` 和 `X-Console-Client`。旧网页首次连接时可用 `if_unset: true` 导入原浏览器偏好，已有设备设置优先。

## 批量应用模型更新

在 `robot_model_deploy.py` 命令末尾加 `--stage-only`，即可将模型暂存到实机，同时保持机器人当前运行状态。每个槽位保留最后一次成功上传的文件，暂存列表在服务重启后仍会保留。

也可以在 Studio 选中槽位，点击「替换模型」，选择本机或实机上的 ONNX 文件。选定文件即加入「待应用模型」，可继续切换槽位并选取其他文件。

各槽位上传完成后，到 Studio 的「模型管理」点击「应用更新」。本次确认会应用列表中的所有模型。策略运行时，Studio 为整批更新执行一次休息和恢复流程。校验失败的槽位留在列表中，可重新上传后重试。

「当前路径」和 SHA-256 对应机器人已加载的模型，上传的模型名称保留原始文件名。脚本可以使用「固定入口」显示的 `policies/` 路径。应用更新或恢复默认后，固定入口会指向已应用的版本。行走槽位的固定入口是 `policies/velocity.onnx`，`velstand` 空槽位没有固定入口。

## 三维模型许可

WonderDuck 机器人 GLB 模型采用 CC BY-NC-SA 4.0。[署名和修改说明](console/web/public/assets/imu-viewer-resources/NOTICE.txt) · [许可证全文](console/web/public/assets/imu-viewer-resources/CC-BY-NC-SA-4.0.txt)

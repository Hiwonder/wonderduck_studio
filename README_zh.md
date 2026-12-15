<div align="center">

<img src="https://raw.githubusercontent.com/Hiwonder/wonderduck/main/docs/media/studio-console-zh.jpg" alt="WonderDuck Studio 网页控制台" width="92%" />

# WonderDuck Studio

**WonderDuck 机器鸭板端 Web 控制台与 ONNX 策略部署中心**

[![License: AGPL-3.0](https://img.shields.io/badge/Code-AGPL--3.0-blue.svg)](LICENSE)
[![3D Model: CC BY-NC-SA 4.0](https://img.shields.io/badge/3D%20GLB-CC%20BY--NC--SA%204.0-orange.svg)](console/web/public/assets/imu-viewer-resources/CC-BY-NC-SA-4.0.txt)
[![Main Repo](https://img.shields.io/badge/主控仓库-Hiwonder%2Fwonderduck-black.svg)](https://github.com/Hiwonder/wonderduck)
[![RL Stack](https://img.shields.io/badge/RL训练-Hiwonder%2Fwonderduck__rl-FF7A2F.svg)](https://github.com/Hiwonder/wonderduck_rl)

[**浏览器直接访问（`http://设备IP:8090`）**](#简介) · [**体验在线仿真器**](https://wonderrl.hiwonder.com.cn/WonderDuck/Simulator/) · [**国内产品官网**](https://hiwonder.com.cn/product-detail/WonderDuck.html) · [**天猫购买**](https://detail.tmall.com/item.htm?id=1098489279281)

[English](README.md) | **简体中文**

</div>

---

## 简介

**WonderDuck Studio** 是运行在 WonderDuck 机器鸭板端的免安装网页控制台。机器人开机后，在同一局域网内的浏览器打开 `http://设备IP:8090` 即可使用。前端基于 Vite + Three.js（`console/web/`），配合后端服务（`console/server.py`）和 Rust 网页手柄服务（`webpadd/`），实现运动控制、三维姿态监控、参数校准与强化学习模型管理。

> [!NOTE]
> 请在可信的局域网环境中使用控制台。机器人的固件升级、OTA 回滚保护与交叉编译部署流程，请参阅主仓库 **[Hiwonder/wonderduck](https://github.com/Hiwonder/wonderduck)**（[Gitee 镜像](https://gitee.com/hiwonder_official/wonderduck)）。

---

## WonderDuck 开源生态联动

| 组件 | 仓库 / 入口 | 职责定位 |
| :--- | :--- | :--- |
| **板端主控运行时** | **[Hiwonder/wonderduck](https://github.com/Hiwonder/wonderduck)** | Rust 核心守护进程（`robotd`、`padd`、`mediad`、`updater`），以子模块集成 Studio |
| **Web 控制台 (Studio)** | **[Hiwonder/wonderduck_studio](https://github.com/Hiwonder/wonderduck_studio)** *（本仓库）* | `:8090` 网页控制台、3D IMU 姿态可视化、舵机校准与 `.onnx` 模型部署 |
| **强化学习训练工程** | **[Hiwonder/wonderduck_rl](https://github.com/Hiwonder/wonderduck_rl)** | MuJoCo Warp PPO 训练并导出 `.onnx` 策略，可直接上传到 Studio 在真机运行 |
| **开源硬件与结构** | **[Hiwonder/wonderduck_hardware](https://github.com/Hiwonder/wonderduck_hardware)** | 45 个 3D 打印结构件（STL）与 RK3566 扩展板 / 电源板原理图 |
| **在线浏览器仿真器** | **[wonderrl.hiwonder.com.cn](https://wonderrl.hiwonder.com.cn/WonderDuck/Simulator/)** | 浏览器内快速体验内置动作策略（[海外英文版](https://wonderrl.hiwonder.com/WonderDuck/Simulator/)） |

---

## 核心功能模块

- **运动控制与 WebRTC 实时图传**：提供双摇杆虚拟遥控、ToF 测距与帧率叠加显示、低延迟摄像头图传，并可一键切换目标追踪、行人跟随、ToF 避障行走等视觉玩法。
- **设备状态与 3D 姿态同步**：接入双 `QMI8658` 六轴 IMU（躯干 + 头部），支持 Three.js 三维模型跟随实体姿态实时转动，展示舵机总线轮询状态与电池电压预警。
- **IMU 校准与舵机调试**：内置躯干 / 头部 IMU 标定采集曲线、关节偏置微调、全机卸力/上力切换与在线参数调优。
- **动作编辑器**：可视化编辑与试运行自定义关节关键帧动作组。
- **ONNX 模型管理（Sim-to-Real 部署入口）**：支持将 **[wonderduck_rl](https://github.com/Hiwonder/wonderduck_rl)** 或 **WonderRL 桌面端**训练导出的 `.onnx` 策略文件直接上传到机器鸭并绑定动作槽位（`model_deploy.py`），无需重新编译固件。
- **网络管理与可视化 OTA**：配置局域网 Wi-Fi 并在「系统设置 → 软件版本 → 检查更新」中一键完成带异常回滚保护的版本升级（Studio 0.2.0+）。

---

## 目录结构

| 路径 | 说明 |
| :--- | :--- |
| `console/server.py` | Studio 后端服务（`:8090`），对接 `robotd` 控制接口、网络配置与 OTA 更新 |
| `console/model_deploy.py`、`console/robot_model_deploy.py` | 自定义 ONNX 策略的校验与板端槽位部署模块 |
| `console/web/` | 基于 Vite + Three.js (`0.180.0`) 的网页前端源码（`src/`）与构建产物（`build/`） |
| `console/tests/` | Studio 后端与模型部署自动化测试 |
| `webpadd/` | Rust 网页虚拟手柄服务（`webpadd`）及 systemd 配置 |

---

## 前端本地构建与联调

`wonderduck_studio` 作为子模块挂载在主仓库 [Hiwonder/wonderduck](https://github.com/Hiwonder/wonderduck) 的 `extensions/wonderduck_studio` 目录下：

```bash
cd console/web
npm ci
npm run build   # 构建输出至 console/web/build/
```

如需编译 `webpadd` 并同步部署到 WonderDuck 实机，请参阅主仓库的 [更新、编译与部署指南](https://github.com/Hiwonder/wonderduck/blob/main/docs/update-and-deployment_zh.md#在电脑上交叉编译)。

---

## 开源协议

- 控制台与服务端源码采用 [AGPL-3.0 许可证](LICENSE)。
- 控制台三维视图中使用的 WonderDuck GLB 模型采用 **CC BY-NC-SA 4.0**：[署名和修改说明](console/web/public/assets/imu-viewer-resources/NOTICE.txt) · [许可证全文](console/web/public/assets/imu-viewer-resources/CC-BY-NC-SA-4.0.txt)。

## 相关资源

- **在线课程与文档**：[幻尔课程中心](https://hiwonder.com.cn/course.html) · [英文 Wiki](https://wiki.hiwonder.com/projects/WonderDuck/en/latest/)
- **购买产品**：[天猫官方店](https://detail.tmall.com/item.htm?id=1098489279281) · [海外官网商城](https://www.hiwonder.com/products/wonderduck?variant=44712030797911&utm_source=gi) · [Amazon US](https://www.amazon.com/dp/B0HT3L5KDB)
- **技术社区**：[Hiwonder 中文社区](https://forum.hiwonder.com.cn/) · [Global Forum](https://forum.hiwonder.com/)

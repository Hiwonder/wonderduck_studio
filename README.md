<div align="center">

<img src="https://raw.githubusercontent.com/Hiwonder/wonderduck/main/docs/media/studio-console-zh.jpg" alt="WonderDuck Studio Web Console" width="92%" />

# WonderDuck Studio

**Zero-Install Web Console & ONNX Deployment Interface for the Hiwonder WonderDuck Robot**

[![License: AGPL-3.0](https://img.shields.io/badge/Code-AGPL--3.0-blue.svg)](LICENSE)
[![3D Model: CC BY-NC-SA 4.0](https://img.shields.io/badge/3D%20GLB-CC%20BY--NC--SA%204.0-orange.svg)](console/web/public/assets/imu-viewer-resources/CC-BY-NC-SA-4.0.txt)
[![Main Repo](https://img.shields.io/badge/Runtime-Hiwonder%2Fwonderduck-black.svg)](https://github.com/Hiwonder/wonderduck)
[![RL Stack](https://img.shields.io/badge/RL-Hiwonder%2Fwonderduck__rl-FF7A2F.svg)](https://github.com/Hiwonder/wonderduck_rl)

[**Open in Browser (`http://DEVICE_IP:8090`)**](#overview) · [**Online Simulator**](https://wonderrl.hiwonder.com/WonderDuck/Simulator/) · [**Official Wiki**](https://wiki.hiwonder.com/projects/WonderDuck/en/latest/) · [**Buy WonderDuck**](https://www.hiwonder.com/products/wonderduck)

**English** | [简体中文](README_zh.md)

</div>

---

## Overview

**WonderDuck Studio** is the onboard web console running on the WonderDuck robot (`http://DEVICE_IP:8090`). Built with a lightweight Python backend (`console/server.py`), a Vite + Three.js web frontend (`console/web/`), and a Rust web gamepad bridge (`webpadd/`), Studio connects you to the robot over Wi-Fi with zero client installation.

> [!NOTE]
> Use the console on a trusted local network. For full robot firmware updates, OTA recovery, and cross-compilation instructions, see the main repository **[Hiwonder/wonderduck](https://github.com/Hiwonder/wonderduck)** ([Gitee mirror](https://gitee.com/hiwonder_official/wonderduck)).

---

## WonderDuck Open-Source Ecosystem

| Component | Repository / Link | Role |
| :--- | :--- | :--- |
| **Onboard Runtime** | **[Hiwonder/wonderduck](https://github.com/Hiwonder/wonderduck)** | Rust control daemons (`robotd`, `padd`, `mediad`, `updater`), includes Studio as a git submodule |
| **Web Console (Studio)** | **[Hiwonder/wonderduck_studio](https://github.com/Hiwonder/wonderduck_studio)** *(this repo)* | Robot web console (`:8090`), 3D IMU viewer, servo calibration & ONNX model deployment |
| **RL Training Stack** | **[Hiwonder/wonderduck_rl](https://github.com/Hiwonder/wonderduck_rl)** | MuJoCo Warp PPO training & ONNX policy export for direct upload into Studio |
| **Hardware CAD & PCB** | **[Hiwonder/wonderduck_hardware](https://github.com/Hiwonder/wonderduck_hardware)** | Open-source 3D STL files and RK3566 / power board schematics |
| **Online Simulator** | **[wonderrl.hiwonder.com](https://wonderrl.hiwonder.com/WonderDuck/Simulator/)** | Quick browser try-out of built-in policies ([China Mirror](https://wonderrl.hiwonder.com.cn/WonderDuck/Simulator/)) |

---

## Key Capabilities

- **Motion Control & WebRTC FPV**: Dual-stick virtual gamepad, ToF distance & FPS readout, and low-latency camera video streaming (`WebRTC`) alongside built-in AI modes (target tracking, person following, ToF obstacle avoidance).
- **Real-Time Device Status & 3D Telemetry**: Live dual-IMU orientation (`QMI8658` body & head), interactive Three.js 3D robot pose viewer, bus polling diagnostics, servo temperatures, and battery voltage warnings.
- **IMU & Servo Calibration**: Guided body/head IMU calibration charts, live parameter tuning, and individual servo offset / torque controls.
- **Action Editor**: Visual timeline editor for custom keyframe sequences and servo poses.
- **ONNX Model Management (Sim2Real)**: Upload custom `.onnx` policies exported from **[wonderduck_rl](https://github.com/Hiwonder/wonderduck_rl)** or **WonderRL Desktop**, bind them to robot behavior slots (`model_deploy.py`), and hot-swap policies without reflashing firmware.
- **Network & Visual OTA Updates**: Connect WonderDuck to Wi-Fi and trigger rollback-safe software updates directly from **Settings → Software version → Check for updates** (Studio 0.2.0+).

---

## Repository Structure

| Path | Description |
| :--- | :--- |
| `console/server.py` | Console HTTP/API server (`:8090`) bridging the web UI with `robotd`, network settings & OTA |
| `console/model_deploy.py`, `console/robot_model_deploy.py` | Validation and deployment pipeline for `.onnx` RL policies on-device |
| `console/web/` | Vite + Three.js (`0.180.0`) frontend source (`src/`) and prebuilt assets (`build/`) |
| `console/tests/` | Automated tests for console backend and deployment flows |
| `webpadd/` | Rust web-gamepad daemon & systemd unit (`webpadd`) |

---

## Frontend Development & Deployment

`wonderduck_studio` is mounted inside **[Hiwonder/wonderduck](https://github.com/Hiwonder/wonderduck)** at `extensions/wonderduck_studio`.

```bash
cd console/web
npm ci
npm run build   # outputs to console/web/build/
```

To cross-compile `webpadd` and deploy updated Studio builds to your physical WonderDuck, follow the build and sync commands in [Hiwonder/wonderduck](https://github.com/Hiwonder/wonderduck#cross-compile-on-a-computer).

---

## Licenses

- Studio source code is licensed under [AGPL-3.0](LICENSE).
- The bundled WonderDuck 3D GLB model for the IMU viewer is licensed under **CC BY-NC-SA 4.0**: [Attribution and modifications](console/web/public/assets/imu-viewer-resources/NOTICE.txt) · [License text](console/web/public/assets/imu-viewer-resources/CC-BY-NC-SA-4.0.txt).

## Related Links

- **Official Wiki**: https://wiki.hiwonder.com/projects/WonderDuck/en/latest/
- **Buy WonderDuck**: [Global Store](https://www.hiwonder.com/products/wonderduck) · [China Tmall](https://detail.tmall.com/item.htm?id=1098489279281)
- **Community Forum**: [Global Forum](https://forum.hiwonder.com/) · [China Forum](https://forum.hiwonder.com.cn/)

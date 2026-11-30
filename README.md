# WonderDuck Studio

English | [简体中文](README_zh.md)

WonderDuck Studio is the robot's web console for motion control, device status, action editing, calibration, and model management. Once the robot has started, open `http://DEVICE_IP:8090` in a browser.

For update and deployment instructions, see the WonderDuck README on [GitHub](https://github.com/Hiwonder/wonderduck) or [Gitee](https://gitee.com/hiwonder_official/wonderduck). Use the console on a trusted local network.

## Studio language API

The app can read the device's Studio language with `GET /api/language`. This endpoint needs no session headers. It returns `language` (`zh` or `en`) and `configured`. The default response is `{"language":"zh","configured":false}`. After a language is saved, the preference persists across restarts. `GET /api/info` also includes it under `studio_language`.

Studio saves the preference via `POST /api/language` with a body such as `{"language":"en"}` and the `X-Console-Token` and `X-Console-Client` headers. An older browser can include `"if_unset":true` to import a locally saved preference on first use without replacing a saved device preference.

## 3D model license

The WonderDuck robot GLB model is licensed under CC BY-NC-SA 4.0. [Attribution and modifications](console/web/public/assets/imu-viewer-resources/NOTICE.txt) · [License text](console/web/public/assets/imu-viewer-resources/CC-BY-NC-SA-4.0.txt)

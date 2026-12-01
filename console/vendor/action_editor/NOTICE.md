# 通用动作组件

`models.py`、`csv_document.py` 和 `offset_profile.py` 来自 `robot-studio-common`，
提交 `9dc00a68b80ff1b38bfb9c242b28175e24a02c40`，遵循本目录的 LGPL-3.0 许可。
为兼容 Python 3.8，在 CSV 行宽已经验证后将 `zip(..., strict=True)` 改为 `zip(...)`。
2026-12-02 按 WonderDuck 的 CSV 动作接口裁剪了上游的 `.d6a` 导入器和动作帧辅助构造函数。

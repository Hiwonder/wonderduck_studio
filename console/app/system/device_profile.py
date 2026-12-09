"""Read the configured device profile used for product and platform selection."""

import json
from pathlib import Path
import re


DEVICE_VERSION_FILE = Path("/etc/robot/device-version.json")
PROFILE_PATTERN = re.compile(r"WD-(?P<platform>[A-Z0-9]+)(?:-[A-Z0-9]+)*\Z")


def profile_platform(profile):
    match = PROFILE_PATTERN.fullmatch(profile) if isinstance(profile, str) else None
    if match is None:
        raise ValueError("设备配置码无效")
    return match.group("platform")


def read_device_profile(path=DEVICE_VERSION_FILE):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("无法读取设备配置码") from error
    if not isinstance(data, dict):
        raise ValueError("设备信息文件格式无效")
    profile = data.get("device_profile")
    if profile is None:
        return None
    profile_platform(profile)
    return profile

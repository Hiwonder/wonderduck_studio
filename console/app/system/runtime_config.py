"""Shared paths for the robot runtime used by Studio services."""

import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading


RELEASE_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-dev\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))?\Z")
REVISION = re.compile(r"[0-9a-f]{40}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
PALETTES = frozenset(("white_orange", "yellow_black", "black_orange", "navy"))
DEFAULT_PALETTE = "yellow_black"
DEFAULT_PALETTE_PATH = Path.home() / ".config" / "wonderduck-studio" / "model-palette.json"
DEFAULT_NETWORK_ANNOUNCEMENT_PATH = Path.home() / ".config" / "wonderduck-studio" / "network-announcement.json"
DEFAULT_LANGUAGE_PATH = Path.home() / ".config" / "wonderduck-studio" / "language.json"
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")


def boot_id():
    try:
        return BOOT_ID_PATH.read_text(encoding="ascii").strip() or None
    except OSError:
        return None


class StudioLanguageStore:
    def __init__(self, path=DEFAULT_LANGUAGE_PATH):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.language = "zh"
        self.default_language = None
        self.active_boot_id = None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            language = data.get("language") if isinstance(data, dict) else None
            default = data.get("default_language") if isinstance(data, dict) else None
            if language not in ("zh", "en") or default not in (None, "zh", "en"):
                raise ValueError("Studio 语言设置无效")
            self.default_language = default
            self.active_boot_id = data.get("boot_id")
            current_boot = boot_id()
            self.language = (default if default and current_boot and self.active_boot_id != current_boot else language)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            logging.warning("读取 Studio 语言失败：%s", error)

    def snapshot(self):
        with self.lock:
            return dict(language=self.language, default_language=self.default_language,
                        configured=self.default_language is not None)

    def save(self, language, *, make_default=False, if_unset=False):
        if language not in ("zh", "en") or type(make_default) is not bool or type(if_unset) is not bool:
            raise ValueError("Studio 语言设置无效")
        with self.lock:
            if if_unset and self.default_language is not None:
                return dict(language=self.language, default_language=self.default_language, configured=True)
            default = language if make_default and (not if_unset or self.default_language is None) else self.default_language
            current_boot = boot_id()
            if (language != self.language or default != self.default_language or not self.path.exists()
                    or current_boot != self.active_boot_id):
                data = dict(language=language)
                if default is not None:
                    data["default_language"] = default
                if current_boot:
                    data["boot_id"] = current_boot
                write_setting(self.path, data)
                self.language = language
                self.default_language = default
                self.active_boot_id = current_boot
            return dict(language=self.language, default_language=self.default_language,
                        configured=self.default_language is not None)


def write_setting(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".tmp", dir=str(path.parent))
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


class ModelPaletteStore:
    """Keep the 3D palette in the device owner's persistent configuration."""

    def __init__(self, path=DEFAULT_PALETTE_PATH):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.value = DEFAULT_PALETTE
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            value = data.get("palette") if isinstance(data, dict) else None
            if value not in PALETTES:
                raise ValueError("模型配色无效")
            self.value = value
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError) as error:
            logging.warning("读取模型配色失败，使用默认配色：%s", error)

    def snapshot(self):
        with self.lock:
            return dict(palette=self.value)

    def save(self, palette):
        if not isinstance(palette, str) or palette not in PALETTES:
            raise ValueError("模型配色无效")
        with self.lock:
            if palette == self.value:
                return dict(palette=self.value)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, name = tempfile.mkstemp(prefix=".model-palette-", suffix=".tmp", dir=str(self.path.parent))
            temporary = Path(name)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    json.dump(dict(palette=palette), stream, ensure_ascii=False)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(str(temporary), str(self.path))
                self.value = palette
                directory = os.open(str(self.path.parent), os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                if temporary.exists():
                    temporary.unlink()
            return dict(palette=self.value)


class AudioToggleStore:
    """Persist an audio setting shared with the robot's playback process."""

    def __init__(self, path, invalid_message):
        self.path = Path(path)
        self.invalid_message = invalid_message
        self.lock = threading.Lock()

    def snapshot(self):
        with self.lock:
            try:
                value = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return dict(enabled=True)
            if not isinstance(value, dict) or type(value.get("enabled")) is not bool:
                raise ValueError(self.invalid_message)
            return dict(enabled=value["enabled"])

    def save(self, enabled):
        if type(enabled) is not bool:
            raise ValueError(self.invalid_message)
        with self.lock:
            write_setting(self.path, dict(enabled=enabled))
            return dict(enabled=enabled)


def robot_root(value=None):
    """Resolve the configured robot directory independently of the Studio checkout."""
    if value is None:
        value = os.environ.get("ROBOT_ROOT", str(Path.home() / "wonderduck"))
    return Path(value).expanduser().resolve()


def software_build(root=None, identity_path=Path("/run/robotd/identity.json")):
    """Report the software version and, for an installed release, its bundle digest."""
    def read_object(path):
        try:
            with path.open("r", encoding="utf-8") as stream:
                text = stream.read(16385)
            value = json.loads(text) if len(text) <= 16384 else None
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError, UnicodeError):
            return {}

    marker = read_object(robot_root(root) / ".runtime-release.json")
    version, tag, source = marker.get("version"), marker.get("tag"), marker.get("source_revision")
    release = (version if marker.get("install_status") == "installed" and isinstance(version, str)
               and RELEASE_VERSION.fullmatch(version) and tag == "v" + version
               and isinstance(source, str) and REVISION.fullmatch(source) else None)
    digest = marker.get("sha256")
    if not isinstance(digest, str) or not SHA256.fullmatch(digest):
        digest = None
    identity = read_object(Path(identity_path))
    running = identity.get("revision")
    local_version = identity.get("version")
    if not isinstance(local_version, str) or not RELEASE_VERSION.fullmatch(local_version):
        local_version = None
    if release and running == source:
        return release, digest
    if local_version:
        return local_version, None
    if isinstance(running, str) and REVISION.fullmatch(running):
        return "本地构建 · " + running[:8], None
    return release, digest if release else None


def software_version(root=None, identity_path=Path("/run/robotd/identity.json")):
    """Report the installed release or the version of the running local build."""
    return software_build(root, identity_path)[0]

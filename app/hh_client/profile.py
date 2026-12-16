# app/hh_client/profile.py
"""Замороженный отпечаток браузерного профиля аккаунта.

Один persistent-профиль = один набор неизменяемых параметров (UA, Client
Hints, platform, locale, timezone, WebGL, fonts, viewport). При изменении
версии Chromium (или схемы отпечатка) отпечаток пересоздаётся целиком:
эмпирика показала, что `context(user_agent=...)` меняет только
`User-Agent`/`navigator.userAgent`, но не `Sec-CH-UA` и не
`navigator.userAgentData` — старый UA рядом с новыми Client Hints выглядит
как подмена и детектируется.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

FINGERPRINT_SCHEMA_VERSION = 1
PROFILE_METADATA_FILE = "hh_profile.json"
DEFAULT_BROWSER_VERSION = "131.0.0.0"

VIEWPORT = {"width": 1440, "height": 900}
LOCALE = "ru-RU"
LANGUAGES = ("ru-RU",)
TIMEZONE = "Europe/Moscow"
PLATFORM = "Win32"
PLATFORM_WINDOWS = "Windows"
PLATFORM_VERSION = "10.0.0"

# Реалистичные наборы WebGL-рендерера. Выбираются детерминированно по seed
# профиля и больше не меняются до смены версии/схемы отпечатка.
_WEBGL_PROFILES = (
    (
        "Google Inc. (NVIDIA)",
        "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)",
    ),
    (
        "Google Inc. (NVIDIA)",
        "ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 SUPER Direct3D11 vs_5_0 ps_5_0, D3D11)",
    ),
    (
        "Google Inc. (Intel)",
        "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)",
    ),
    (
        "Google Inc. (AMD)",
        "ANGLE (AMD, AMD Radeon RX 580 Direct3D11 vs_5_0 ps_5_0, D3D11)",
    ),
)

# Список шрифтов — часть замороженного профиля (стабильное окружение
# контейнера + метаданные для диагностики). Не пытаемся подменять
# document.fonts: это ломает вёрстку и само по себе является маркером.
_WINDOWS_FONTS = (
    "Arial",
    "Calibri",
    "Cambria",
    "Consolas",
    "Courier New",
    "Georgia",
    "Segoe UI",
    "Tahoma",
    "Times New Roman",
    "Trebuchet MS",
    "Verdana",
)
_HARDWARE_CONCURRENCY = (4, 8, 12, 16)
_DEVICE_MEMORY = (8,)


@dataclass(frozen=True)
class ProfileFingerprint:
    version: str
    browser_version: str
    user_agent: str
    sec_ch_ua: str
    sec_ch_ua_mobile: str
    sec_ch_ua_platform: str
    platform: str
    platform_version: str
    locale: str
    languages: tuple[str, ...]
    timezone: str
    viewport: dict[str, int]
    webgl_vendor: str
    webgl_renderer: str
    fonts: tuple[str, ...]
    hardware_concurrency: int
    device_memory: int
    brands: tuple[dict[str, str], ...]
    full_version_list: tuple[dict[str, str], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "browser_version": self.browser_version,
            "user_agent": self.user_agent,
            "sec_ch_ua": self.sec_ch_ua,
            "sec_ch_ua_mobile": self.sec_ch_ua_mobile,
            "sec_ch_ua_platform": self.sec_ch_ua_platform,
            "platform": self.platform,
            "platform_version": self.platform_version,
            "locale": self.locale,
            "languages": list(self.languages),
            "timezone": self.timezone,
            "viewport": dict(self.viewport),
            "webgl_vendor": self.webgl_vendor,
            "webgl_renderer": self.webgl_renderer,
            "fonts": list(self.fonts),
            "hardware_concurrency": self.hardware_concurrency,
            "device_memory": self.device_memory,
            "brands": [dict(b) for b in self.brands],
            "full_version_list": [dict(b) for b in self.full_version_list],
        }

    @classmethod
    def from_dict(cls, data: Any) -> Optional["ProfileFingerprint"]:
        if not isinstance(data, dict):
            return None
        try:
            brands_raw = data["brands"]
            full_raw = data["full_version_list"]
            if not isinstance(brands_raw, list) or not isinstance(full_raw, list):
                return None
            brands = tuple(
                {"brand": str(item["brand"]), "version": str(item["version"])}
                for item in brands_raw
                if isinstance(item, dict)
            )
            full = tuple(
                {"brand": str(item["brand"]), "version": str(item["version"])}
                for item in full_raw
                if isinstance(item, dict)
            )
            if len(brands) != len(brands_raw) or len(full) != len(full_raw):
                return None
            viewport = data["viewport"]
            if not isinstance(viewport, dict):
                return None
            languages = tuple(str(x) for x in data["languages"])
            fonts = tuple(str(x) for x in data["fonts"])
            return cls(
                version=str(data["version"]),
                browser_version=str(data["browser_version"]),
                user_agent=str(data["user_agent"]),
                sec_ch_ua=str(data["sec_ch_ua"]),
                sec_ch_ua_mobile=str(data["sec_ch_ua_mobile"]),
                sec_ch_ua_platform=str(data["sec_ch_ua_platform"]),
                platform=str(data["platform"]),
                platform_version=str(data["platform_version"]),
                locale=str(data["locale"]),
                languages=languages,
                timezone=str(data["timezone"]),
                viewport={
                    "width": int(viewport["width"]),
                    "height": int(viewport["height"]),
                },
                webgl_vendor=str(data["webgl_vendor"]),
                webgl_renderer=str(data["webgl_renderer"]),
                fonts=fonts,
                hardware_concurrency=int(data["hardware_concurrency"]),
                device_memory=int(data["device_memory"]),
                brands=brands,
                full_version_list=full,
            )
        except (KeyError, TypeError, ValueError):
            return None


def normalize_browser_version(raw: Optional[str]) -> str:
    """Достать версию Chromium вида 145.0.7632.6 из browser.version."""
    match = re.search(r"\d+(?:\.\d+){1,3}", str(raw or ""))
    if not match:
        return DEFAULT_BROWSER_VERSION
    version = match.group(0)
    parts = version.split(".")
    while len(parts) < 4:
        parts.append("0")
    return ".".join(parts[:4])


def profile_version_for(browser_version: Optional[str]) -> str:
    normalized = normalize_browser_version(browser_version)
    return f"v{FINGERPRINT_SCHEMA_VERSION}:{normalized}"


def safe_profile_key(raw: str) -> str:
    """Безопасное имя каталога профиля (без выхода за PROFILES_DIR)."""
    value = str(raw)
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._")
    if cleaned == value and cleaned:
        return cleaned
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:10]
    prefix = (cleaned or "profile")[:40]
    return f"{prefix}-{digest}"


def _brands_for(browser_version: str) -> tuple[
    tuple[dict[str, str], ...], tuple[dict[str, str], ...]
]:
    major = browser_version.split(".")[0]
    brands = (
        {"brand": "Not:A-Brand", "version": "99"},
        {"brand": "Google Chrome", "version": major},
        {"brand": "Chromium", "version": major},
    )
    full = (
        {"brand": "Not:A-Brand", "version": "99.0.0.0"},
        {"brand": "Google Chrome", "version": browser_version},
        {"brand": "Chromium", "version": browser_version},
    )
    return brands, full


def generate_profile_fingerprint(
    seed: str, browser_version: Optional[str]
) -> ProfileFingerprint:
    """Детерминированно сгенерировать отпечаток для seed + версии браузера."""
    normalized = normalize_browser_version(browser_version)
    version = profile_version_for(normalized)
    digest = hashlib.sha256(f"{version}|{seed}".encode("utf-8")).digest()
    vendor, renderer = _WEBGL_PROFILES[digest[0] % len(_WEBGL_PROFILES)]
    hw = _HARDWARE_CONCURRENCY[digest[1] % len(_HARDWARE_CONCURRENCY)]
    mem = _DEVICE_MEMORY[digest[2] % len(_DEVICE_MEMORY)]
    major = normalized.split(".")[0]
    user_agent = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{major}.0.0.0 Safari/537.36"
    )
    brands, full = _brands_for(normalized)
    sec_ch_ua = ", ".join(
        f'"{item["brand"]}";v="{item["version"]}"' for item in brands
    )
    return ProfileFingerprint(
        version=version,
        browser_version=normalized,
        user_agent=user_agent,
        sec_ch_ua=sec_ch_ua,
        sec_ch_ua_mobile="?0",
        sec_ch_ua_platform=f'"{PLATFORM_WINDOWS}"',
        platform=PLATFORM,
        platform_version=PLATFORM_VERSION,
        locale=LOCALE,
        languages=LANGUAGES,
        timezone=TIMEZONE,
        viewport=dict(VIEWPORT),
        webgl_vendor=vendor,
        webgl_renderer=renderer,
        fonts=_WINDOWS_FONTS,
        hardware_concurrency=hw,
        device_memory=mem,
        brands=brands,
        full_version_list=full,
    )


def resolve_fingerprint(
    seed: str,
    browser_version: Optional[str],
    stored_version: Optional[str],
    stored_fingerprint: Any,
) -> tuple[ProfileFingerprint, bool]:
    """Вернуть (fingerprint, refrozen).

    Сохранённый отпечаток переиспользуется, пока совпадает версия схемы и
    браузера. При смене версии (или повреждённых данных) генерируется новый.
    """
    expected = profile_version_for(browser_version)
    stored = ProfileFingerprint.from_dict(stored_fingerprint)
    if (
        stored is not None
        and stored.version == expected
        and (stored_version is None or stored_version == expected)
    ):
        return stored, False
    return generate_profile_fingerprint(seed, browser_version), True


def build_init_script(fp: ProfileFingerprint) -> str:
    """JS-патч для navigator/WebGL в рамках замороженного отпечатка."""
    payload = {
        "platform": fp.platform,
        "languages": list(fp.languages),
        "hardwareConcurrency": fp.hardware_concurrency,
        "deviceMemory": fp.device_memory,
        "brands": [dict(b) for b in fp.brands],
        "fullVersionList": [dict(b) for b in fp.full_version_list],
        "mobile": fp.sec_ch_ua_mobile == "?1",
        "platformName": PLATFORM_WINDOWS,
        "platformVersion": fp.platform_version,
        "architecture": "x86",
        "bitness": "64",
        "uaFullVersion": fp.browser_version,
        "model": "",
        "webglVendor": fp.webgl_vendor,
        "webglRenderer": fp.webgl_renderer,
    }
    data = json.dumps(payload, ensure_ascii=False)
    return f"""(() => {{
  const fp = {data};
  const define = (obj, prop, getter) => {{
    try {{
      Object.defineProperty(obj, prop, {{ get: getter, configurable: true }});
    }} catch (e) {{}}
  }};
  define(navigator, 'webdriver', () => undefined);
  define(navigator, 'platform', () => fp.platform);
  define(navigator, 'language', () => fp.languages[0]);
  define(navigator, 'languages', () => fp.languages.slice());
  define(navigator, 'hardwareConcurrency', () => fp.hardwareConcurrency);
  define(navigator, 'deviceMemory', () => fp.deviceMemory);

  const uaData = {{
    brands: fp.brands,
    mobile: fp.mobile,
    platform: fp.platformName,
    getHighEntropyValues: async () => ({{
      brands: fp.brands,
      fullVersionList: fp.fullVersionList,
      mobile: fp.mobile,
      platform: fp.platformName,
      platformVersion: fp.platformVersion,
      architecture: fp.architecture,
      bitness: fp.bitness,
      model: fp.model,
      uaFullVersion: fp.uaFullVersion,
      wow64: false,
    }}),
    toJSON: () => ({{
      brands: fp.brands,
      mobile: fp.mobile,
      platform: fp.platformName,
    }}),
  }};
  try {{
    Object.defineProperty(Navigator.prototype, 'userAgentData', {{
      get: () => uaData,
      configurable: true,
    }});
  }} catch (e) {{}}

  const patchWebGL = (proto) => {{
    if (!proto || !proto.getParameter) return;
    const original = proto.getParameter;
    proto.getParameter = function(param) {{
      if (param === 37445) return fp.webglVendor;
      if (param === 37446) return fp.webglRenderer;
      return original.call(this, param);
    }};
  }};
  patchWebGL(window.WebGLRenderingContext && window.WebGLRenderingContext.prototype);
  patchWebGL(window.WebGL2RenderingContext && window.WebGL2RenderingContext.prototype);
}})();"""


def load_profile_metadata(
    profile_dir: Path,
) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    path = Path(profile_dir) / PROFILE_METADATA_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None
    except Exception as e:
        logger.warning("Не удалось прочитать метаданные профиля %s: %s", path, e)
        return None, None
    if not isinstance(raw, dict):
        return None, None
    version = raw.get("version")
    fingerprint = raw.get("fingerprint")
    return (
        str(version) if isinstance(version, str) else None,
        fingerprint if isinstance(fingerprint, dict) else None,
    )


def save_profile_metadata(profile_dir: Path, fp: ProfileFingerprint) -> None:
    directory = Path(profile_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / PROFILE_METADATA_FILE
    payload = {"version": fp.version, "fingerprint": fp.to_dict()}
    tmp = directory / f".{PROFILE_METADATA_FILE}.tmp"
    try:
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(path)
    except Exception as e:
        logger.warning("Не удалось сохранить метаданные профиля %s: %s", path, e)
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass

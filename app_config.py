r"""
Gestão de configuração e histórico de downloads do EZTV Torrent Downloader.
Guarda config.json junto ao executável (ou em %APPDATA%\EZTVDownloader se a pasta não for gravável).
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path

from eztv_client import DEFAULT_BASE_URL, DEFAULT_DEST_DIR


def get_app_data_dir() -> Path:
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent

    # Test write permission in base dir; fallback to APPDATA if read-only
    try:
        test_file = base / ".write_test_eztv"
        test_file.write_text("ok", encoding="utf-8")
        test_file.unlink(missing_ok=True)
        return base
    except OSError:
        appdata = os.environ.get("APPDATA") or str(Path.home())
        fallback = Path(appdata) / "EZTVDownloader"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


@dataclass
class AppConfig:
    dest_dir: str = DEFAULT_DEST_DIR
    base_url: str = DEFAULT_BASE_URL
    quality_filter: str = "Qualquer"
    open_filter: str = ""
    skip_downloaded: bool = False
    prefixes: list[str] = field(default_factory=lambda: ["The Curse of Oak Island S14"])

    @classmethod
    def load(cls, config_path: Path | None = None) -> "AppConfig":
        path = config_path or (get_app_data_dir() / "config.json")
        if not path.exists():
            cfg = cls()
            cfg.save(path)
            return cfg
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            cfg = cls(
                dest_dir=raw.get("dest_dir") or DEFAULT_DEST_DIR,
                base_url=raw.get("base_url") or DEFAULT_BASE_URL,
                quality_filter=raw.get("quality_filter") or "Qualquer",
                open_filter=str(raw.get("open_filter") or ""),
                skip_downloaded=bool(raw.get("skip_downloaded", False)),
                prefixes=list(raw.get("prefixes") or []),
            )
            return cfg
        except Exception:
            return cls()

    def save(self, config_path: Path | None = None) -> Path:
        path = config_path or (get_app_data_dir() / "config.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2, ensure_ascii=False), encoding="utf-8")
        return path


class DownloadHistory:
    def __init__(self, history_path: Path | None = None):
        self.path = history_path or (get_app_data_dir() / "history.json")
        self._items: dict[str, dict] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            self._items = {}
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self._items = data if isinstance(data, dict) else {}
        except Exception:
            self._items = {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._items, indent=2, ensure_ascii=False), encoding="utf-8")

    def contains(self, info_hash: str) -> bool:
        return info_hash.lower() in self._items

    def record(self, info_hash: str, title: str, file_path: str) -> None:
        self._items[info_hash.lower()] = {
            "title": title,
            "file_path": file_path,
            "downloaded_at": datetime.now().isoformat(timespec="seconds"),
        }
        self.save()

    def clear(self) -> None:
        self._items.clear()
        self.save()

    def count(self) -> int:
        return len(self._items)

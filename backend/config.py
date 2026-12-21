from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

IS_FROZEN = bool(getattr(sys, "frozen", False))
if IS_FROZEN:
    BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent)).resolve()
    APP_DIR = Path(sys.executable).resolve().parent
else:
    BUNDLE_DIR = Path(__file__).resolve().parents[1]
    APP_DIR = BUNDLE_DIR

ROOT_DIR = APP_DIR
load_dotenv(APP_DIR / ".env", override=False)


def _resolve_dir(raw: str, default_rel: str) -> Path:
    path = Path(raw or default_rel)
    if not path.is_absolute():
        path = (APP_DIR / path).resolve()
    return path


def _detect_browser_exe() -> str:
    env_val = os.getenv("EDGE_EXE", "").strip()
    if env_val and Path(env_val).exists():
        return env_val
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    ]
    for cand in candidates:
        if Path(cand).exists():
            return cand
    return ""


def _seed_frozen_data_if_empty(data_dir: Path) -> None:
    """EXE 首次运行时，自动把内置 seed_data 中的初始笔记与题库复制到同级 data/ 目录。"""
    if not IS_FROZEN:
        return
    seed_root = BUNDLE_DIR / "seed_data"
    if not seed_root.exists():
        return
    for sub in ("notes", "imports"):
        src = seed_root / sub
        dst = data_dir / sub
        if src.exists() and dst.exists() and not any(dst.iterdir()):
            for fp in src.glob("*"):
                if fp.is_file():
                    shutil.copy2(fp, dst / fp.name)


@dataclass(frozen=True)
class Settings:
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_timeout: float
    data_dir: Path
    db_path: Path
    notes_dir: Path
    images_dir: Path
    problems_img_dir: Path
    sketches_dir: Path
    imports_dir: Path
    backups_dir: Path
    exports_dir: Path
    frontend_dir: Path
    jiajiao_dir: Path
    jiajiao_python: str
    edge_exe: str
    app_host: str
    app_port: int

    def ensure_dirs(self) -> None:
        for folder in (
            self.data_dir,
            self.notes_dir,
            self.images_dir,
            self.problems_img_dir,
            self.sketches_dir,
            self.imports_dir,
            self.backups_dir,
            self.exports_dir,
        ):
            folder.mkdir(parents=True, exist_ok=True)
        _seed_frozen_data_if_empty(self.data_dir)


def load_settings() -> Settings:
    data_dir = _resolve_dir(os.getenv("DATA_DIR", ""), "./data")
    images_dir = data_dir / "images"
    frontend_dir = BUNDLE_DIR / "frontend"
    settings = Settings(
        llm_base_url=os.getenv("LLM_BASE_URL", "http://127.0.0.1:3425/v1").rstrip("/"),
        llm_api_key=os.getenv("LLM_API_KEY", "magpie-local"),
        llm_model=os.getenv("LLM_MODEL", "auto/deepseek-v4.1-flash"),
        llm_timeout=float(os.getenv("LLM_TIMEOUT", "90")),
        data_dir=data_dir,
        db_path=data_dir / "kaoyan.db",
        notes_dir=data_dir / "notes",
        images_dir=images_dir,
        problems_img_dir=images_dir / "problems",
        sketches_dir=images_dir / "sketches",
        imports_dir=data_dir / "imports",
        backups_dir=data_dir / "backups",
        exports_dir=data_dir / "exports",
        frontend_dir=frontend_dir,
        jiajiao_dir=Path(os.getenv("JIAJIAO_DIR", r"C:\Users\lenovo\Desktop\家教")),
        jiajiao_python=os.getenv("JIAJIAO_PYTHON", "python"),
        edge_exe=_detect_browser_exe(),
        app_host=os.getenv("APP_HOST", "127.0.0.1"),
        app_port=int(os.getenv("APP_PORT", "8000")),
    )
    settings.ensure_dirs()
    return settings


SETTINGS = load_settings()

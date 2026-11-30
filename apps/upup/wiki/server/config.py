from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

APP_ROOT = Path(os.getenv("UPUP_WIKI_ROOT", str(Path(__file__).resolve().parent.parent))).resolve()
UP_ROOT = APP_ROOT.parent                      # apps/upup
# 语料与脚本仍在仓库根：apps/upup/wiki → apps/upup → apps → 仓库根
PROJECTS_ROOT = Path(os.getenv("UPUP_PROJECTS_ROOT", str(APP_ROOT.parent.parent.parent))).resolve()
REPO_ROOT = PROJECTS_ROOT.parent
# 数据统一落在 upup 的数据目录（P2 可由 UPUP_DATA_DIR 覆盖），不再放 wiki/index/data
DEFAULT_DATA = Path(os.getenv("UPUP_DATA_DIR", str(UP_ROOT / "data"))) / "wiki"
DEFAULT_CORPUS = PROJECTS_ROOT / "docs" / "wiki" / "projects"
WIKI_SCRIPTS = PROJECTS_ROOT / "scripts" / "wiki"


def _path(name: str, legacy: str, default: Path) -> Path:
    """先读新变量名，回退到旧名，最后用默认值。"""
    value = os.getenv(name, os.getenv(legacy))
    return Path(value).expanduser().resolve() if value else default.resolve()


def _env(name: str, legacy: str, default: str) -> str:
    """先读新变量名，回退到旧名，最后用默认值。"""
    return os.getenv(name, os.getenv(legacy, default))


@dataclass(frozen=True)
class Settings:
    corpus_root: Path = DEFAULT_CORPUS
    data_root: Path = DEFAULT_DATA
    use_lancedb: bool = True
    embedding_model: str = "BAAI/bge-small-zh-v1.5"
    offline: bool = True
    rrf_k: int = 60
    chunk_min: int = 160
    chunk_max: int = 1200
    vector_weight: float = 0.5
    bm25_weight: float = 0.5
    overview_weight: float = 0.55


def get_settings() -> Settings:
    """从环境读取配置，不解析 .env 文件或读取密钥。"""
    return Settings(
        corpus_root=_path("UPUP_WIKI_CORPUS", "WIKI_RAG_CORPUS", DEFAULT_CORPUS),
        data_root=_path("UPUP_WIKI_DATA", "WIKI_RAG_DATA", DEFAULT_DATA),
        use_lancedb=_env("UPUP_WIKI_LANCEDB", "WIKI_RAG_LANCEDB", "1").lower() not in {"0", "false", "no"},
        embedding_model=_env("UPUP_WIKI_EMBEDDING_MODEL", "WIKI_RAG_EMBEDDING_MODEL", "BAAI/bge-small-zh-v1.5"),
        offline=_env("UPUP_WIKI_OFFLINE", "WIKI_RAG_OFFLINE", "1").lower() not in {"0", "false", "no"},
        rrf_k=max(1, int(_env("UPUP_WIKI_RRF_K", "WIKI_RAG_RRF_K", "60"))),
        chunk_min=max(1, int(_env("UPUP_WIKI_CHUNK_MIN", "WIKI_RAG_CHUNK_MIN", "160"))),
        chunk_max=max(1, int(_env("UPUP_WIKI_CHUNK_MAX", "WIKI_RAG_CHUNK_MAX", "1200"))),
        vector_weight=max(0.0, float(_env("UPUP_WIKI_VECTOR_WEIGHT", "WIKI_RAG_VECTOR_WEIGHT", "0.5"))),
        bm25_weight=max(0.0, float(_env("UPUP_WIKI_BM25_WEIGHT", "WIKI_RAG_BM25_WEIGHT", "0.5"))),
        overview_weight=max(0.0, min(1.0, float(_env("UPUP_WIKI_OVERVIEW_WEIGHT", "WIKI_RAG_OVERVIEW_WEIGHT", "0.55")))),
    )

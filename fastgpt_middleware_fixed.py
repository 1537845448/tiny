"""
SmartFix -> FastGPT 文件中转服务

接口：
1. POST /sync-tickets
   下载 SmartFix 工单 ZIP，逐个 PDF 上传到 FastGPT 的工单文件夹。

2. POST /proxy-file
   下载 SmartFix 知识库附件，按元数据选择 datasetId，再上传到 FastGPT。

3. POST /route-file
   只预览文件路由，不执行下载或上传。

4. GET /health
   健康检查。

运行：
    pip install -r requirements.txt
    uvicorn fastgpt_middleware_fixed:app --host 0.0.0.0 --port 8080

配置通过环境变量注入；不要把 SmartFix 或 FastGPT 密钥写进源码。
"""

from __future__ import annotations

import io
import json
import logging
import mimetypes
import os
import re
import uuid
import zipfile
from pathlib import PurePosixPath
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import quote, unquote, urlsplit

import httpx
from pypdf import PdfReader
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _env_int(name: str, default: int) -> int:
    value = _env(name, str(default))
    try:
        return int(value)
    except ValueError as exc:
        raise RuntimeError(f"环境变量 {name} 必须是整数") from exc


def _env_float(name: str, default: float) -> float:
    value = _env(name, str(default))
    try:
        return float(value)
    except ValueError as exc:
        raise RuntimeError(f"环境变量 {name} 必须是数字") from exc


def _without_api_suffix(value: str) -> str:
    """Accept either a FastGPT root URL or one ending in ``/api``."""
    normalized = value.rstrip("/")
    return normalized[:-4].rstrip("/") if normalized.endswith("/api") else normalized


UPSTREAM_BASE_URL = _env("UPSTREAM_BASE_URL", "https://smartfix.tianyidl.com").rstrip("/")
UPSTREAM_TOKEN = _env("UPSTREAM_TOKEN") or _env("SMARTFIX_TOKEN")
TICKET_ZIP_PATH = _env(
    "TICKET_ZIP_PATH",
    "/api/maintenance/publics/gpt/noAuth/downloadTiketDataZip",
)

FASTGPT_BASE_URL = _without_api_suffix(
    _env("FASTGPT_BASE_URL", "https://www.tianyizdxt.cn")
)
FASTGPT_API_KEY = _env("FASTGPT_API_KEY")
FASTGPT_DATASET_ID = _env("FASTGPT_DATASET_ID", "6a66d0ea93539733a5f6fa0b")
FASTGPT_ROUTER_DATASET_ID = _env(
    "FASTGPT_ROUTER_DATASET_ID",
    "6a67025a93539733a5f72293",
)
# These folder IDs belonged to the previous deployment.  Leave them empty;
# auto-routed datasets must never receive a parentId from another deployment.
FASTGPT_PARENT_ID_TICKET = _env("FASTGPT_PARENT_ID_TICKET")
FASTGPT_PARENT_ID_KB = _env("FASTGPT_PARENT_ID_KB")
DATASET_PROFILES: list[dict[str, Any]] = []
DATASET_PROFILE_LOAD_ERROR: Optional[str] = None
DEFAULT_TRAINING_TYPE = _env("DEFAULT_TRAINING_TYPE", "chunk")
DEFAULT_CHUNK_SIZE = _env_int("DEFAULT_CHUNK_SIZE", 512)
HTTP_TIMEOUT_SECONDS = _env_float("HTTP_TIMEOUT_SECONDS", 300.0)
# Routing only needs enough text to identify the equipment or business area.
# Keep extraction bounded so a large work-order PDF cannot create an oversized
# FastGPT search request or consume excessive memory.
MAX_ROUTING_PDF_PAGES = 20
MAX_ROUTING_PDF_TEXT_CHARS = 12000
PORT = _env_int("PORT", 8080)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("smartfix-fastgpt-middleware")


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------
class SyncTicketsRequest(BaseModel):
    date: Optional[str] = Field(
        None,
        description="日期 YYYY-MM-DD；不传时由 SmartFix 返回前一天数据",
    )
    token: Optional[str] = None
    datasetId: Optional[str] = None
    apiKey: Optional[str] = None
    trainingType: Optional[str] = None
    chunkSize: Optional[int] = None


class ProxyFileRequest(BaseModel):
    fileUrl: str = Field(..., description="远程文件地址")
    fileName: Optional[str] = Field(None, description="文件名")
    datasetId: Optional[str] = None
    parentId: Optional[str] = Field(
        None,
        description="目标知识库内的目录 ID；自动路由时通常不传",
    )
    sourceTitle: Optional[str] = Field(None, description="SmartFix 知识条目标题")
    title: Optional[str] = Field(None, description="知识条目标题别名")
    categoryName: Optional[str] = Field(None, description="SmartFix 分类名称")
    content: Optional[str] = Field(None, description="知识条目正文，可选")
    text: Optional[str] = Field(None, description="知识条目文本别名，可选")
    apiKey: Optional[str] = None
    trainingType: Optional[str] = None
    chunkSize: Optional[int] = None


class RouteFileRequest(BaseModel):
    fileName: Optional[str] = None
    datasetId: Optional[str] = None
    sourceTitle: Optional[str] = None
    title: Optional[str] = None
    categoryName: Optional[str] = None
    content: Optional[str] = None
    text: Optional[str] = None


app = FastAPI(
    title="SmartFix FastGPT 文件中转服务",
    version="2.0.0",
)


@app.on_event("startup")
def load_profiles_on_startup() -> None:
    logger.info("启动时只使用路由索引 RAG，不加载业务知识库树")


# ---------------------------------------------------------------------------
# 通用辅助函数
# ---------------------------------------------------------------------------
def _required(value: str, name: str) -> str:
    value = (value or "").strip()
    if not value:
        raise HTTPException(status_code=500, detail=f"服务端未配置 {name}")
    return value


def _fastgpt_api_key(value: Optional[str]) -> str:
    key = (value or FASTGPT_API_KEY).strip()
    key = _required(key, "FASTGPT_API_KEY")
    return key if key.lower().startswith("bearer ") else f"Bearer {key}"


def _dataset_id(value: Optional[str]) -> str:
    return _required(value or FASTGPT_DATASET_ID, "FASTGPT_DATASET_ID")


TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]{2,}", re.IGNORECASE)
ROUTE_FIELDS = (
    "fileName",
    "sourceTitle",
    "title",
    "categoryName",
    "content",
    "text",
)
MIN_MATCH_SCORE = 2.5
MIN_SCORE_MARGIN = 1.0
RAG_ROUTER_LIMIT = 5000  # FastGPT searchTest limit is a token budget, not result count.
RAG_MIN_EMBEDDING_SCORE = 0.40
RAG_MIN_EMBEDDING_MARGIN = 0.08
ROUTE_DATASET_ID_RE = re.compile(
    r"ROUTE_DATASET_ID\s*[:=]\s*([a-z0-9-]+)",
    re.IGNORECASE,
)


def _normalize(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "").casefold())


def _tokens(value: Any) -> list[str]:
    return TOKEN_RE.findall(_normalize(value))


def _query_parts(metadata: Mapping[str, Any]) -> list[tuple[str, str]]:
    parts: list[tuple[str, str]] = []
    for field in ROUTE_FIELDS:
        value = _normalize(metadata.get(field))
        if field == "fileName" and "." in value:
            value = value.rsplit(".", 1)[0]
        if value:
            parts.append((field, value))
    return parts


def _profile_text(profile: Mapping[str, Any]) -> str:
    return _normalize(" ".join(
        str(profile.get(field) or "")
        for field in ("name", "path", "rootFolder", "category", "intro", "contentText")
    ))


def _score_profile(
    metadata: Mapping[str, Any],
    profile: Mapping[str, Any],
) -> tuple[float, list[str]]:
    target = _profile_text(profile)
    name = _normalize(profile.get("name"))
    path = _normalize(profile.get("path"))
    score = 0.0
    reasons: list[str] = []

    for field, value in _query_parts(metadata):
        if value == name and value:
            score += 12
            reasons.append(f"{field}=知识库名称")
        elif value and len(value) >= 3 and value in name:
            score += 8
            reasons.append(f"{field}包含知识库名称")
        elif name and len(name) >= 3 and name in value:
            score += 10
            reasons.append(f"知识库名称包含{field}")
        elif value and len(value) >= 3 and value in path:
            score += 6
            reasons.append(f"{field}包含目录路径")

        token_hits = [
            token
            for token in _tokens(value)
            if len(token) >= 2 and not token.isdigit() and token in target
        ]
        if token_hits:
            score += min(4.0, 1.25 * len(set(token_hits)))
            reasons.append(f"{field}命中关键词: {','.join(sorted(set(token_hits))[:4])}")

    if _normalize(metadata.get("fileName")) and _normalize(metadata.get("fileName")) in target:
        score += 1
    if _normalize(metadata.get("sourceTitle")) and _normalize(metadata.get("sourceTitle")) in target:
        score += 1
    return score, reasons


def _dataset_nodes(client: httpx.Client, parent_id: Optional[str]) -> list[dict[str, Any]]:
    url = f"{FASTGPT_BASE_URL}/api/core/dataset/list"
    headers = {"Authorization": _fastgpt_api_key(FASTGPT_API_KEY)}
    if parent_id:
        # This deployment's list API only honors parentId in the POST form
        # used by its web console.  A GET with parentId returns root data.
        response = client.post(url, headers=headers, json={"parentId": parent_id})
    else:
        response = client.get(url, headers=headers, params={"parentId": ""})
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("code") not in (None, 0, 200):
        raise RuntimeError(f"知识库列表接口返回异常: {payload}")
    data = payload.get("data") or []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _load_dataset_profiles_from_api() -> list[dict[str, Any]]:
    """Recursively read the deployment's dataset tree into routing profiles."""
    profiles: list[dict[str, Any]] = []
    visited: set[str] = set()

    with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=True) as client:
        def walk(parent_id: Optional[str], ancestors: list[str]) -> None:
            marker = parent_id or "<root>"
            if marker in visited:
                return
            visited.add(marker)
            for item in _dataset_nodes(client, parent_id):
                item_id = str(item.get("_id") or "").strip()
                name = str(item.get("name") or "").strip()
                if not item_id or not name:
                    continue
                item_type = item.get("type")
                if item_type == "folder":
                    walk(item_id, [*ancestors, name])
                    continue
                if item_type != "dataset":
                    continue
                if item_id in {FASTGPT_DATASET_ID, FASTGPT_ROUTER_DATASET_ID}:
                    continue
                path_parts = [*ancestors, name]
                intro = str(item.get("intro") or "")
                profiles.append(
                    {
                        "datasetId": item_id,
                        "name": name,
                        "path": " / ".join(path_parts),
                        "intro": intro,
                        "contentText": f"知识库名称：{name}；目录路径：{' / '.join(path_parts)}；知识库简介：{intro}",
                        "rootFolder": ancestors[0] if ancestors else "",
                        "category": ancestors[-1] if ancestors else "",
                    }
                )

        walk(None, [])

    # Some tenant deployments expose the same dataset both at root and below
    # its legacy folder.  Keep one profile per datasetId and prefer the
    # shortest path so duplicate records cannot make a valid match ambiguous.
    unique: dict[str, dict[str, Any]] = {}
    for profile in profiles:
        dataset_id = str(profile["datasetId"])
        current = unique.get(dataset_id)
        if current is None or len(str(profile.get("path", "")).split(" / ")) < len(
            str(current.get("path", "")).split(" / ")
        ):
            unique[dataset_id] = profile
    return list(unique.values())


def _refresh_dataset_profiles() -> None:
    global DATASET_PROFILES, DATASET_PROFILE_LOAD_ERROR
    try:
        profiles = _load_dataset_profiles_from_api()
        if not profiles:
            raise RuntimeError("知识库列表为空")
        DATASET_PROFILES = profiles
        DATASET_PROFILE_LOAD_ERROR = None
        logger.info("已加载知识库画像: %d 个 dataset", len(profiles))
    except Exception as exc:
        DATASET_PROFILE_LOAD_ERROR = str(exc)
        logger.warning("加载知识库画像失败，将仅使用待分类库: %s", exc)


def _route_query(metadata: Mapping[str, Any]) -> str:
    fields = (
        ("文件名", metadata.get("fileName")),
        ("来源标题", metadata.get("sourceTitle")),
        ("标题", metadata.get("title")),
        ("分类", metadata.get("categoryName")),
        ("正文", metadata.get("content") or metadata.get("text")),
    )
    parts = [f"{label}: {str(value).strip()}" for label, value in fields if str(value or "").strip()]
    return "\n".join(parts)[:8000]


def _search_router_index(metadata: Mapping[str, Any]) -> list[dict[str, Any]]:
    query = _route_query(metadata)
    if not query or not FASTGPT_ROUTER_DATASET_ID:
        return []

    url = f"{FASTGPT_BASE_URL}/api/core/dataset/searchTest"
    body = {
        "datasetId": FASTGPT_ROUTER_DATASET_ID,
        "text": query,
        "limit": RAG_ROUTER_LIMIT,
        "similarity": 0,
        "searchMode": "mixedRecall",
        "usingReRank": False,
    }
    headers = {"Authorization": _fastgpt_api_key(FASTGPT_API_KEY)}
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=True) as client:
            response = client.post(url, headers=headers, json=body)
        response.raise_for_status()
        payload = response.json()
        if payload.get("code") not in (None, 0, 200):
            raise RuntimeError(f"路由索引检索返回异常: {payload}")
        data = payload.get("data") or {}
        results = data.get("list") if isinstance(data, dict) else None
        return [item for item in results if isinstance(item, dict)] if isinstance(results, list) else []
    except Exception as exc:
        logger.warning("路由索引检索失败: %s", exc)
        return []


def _result_score(result: Mapping[str, Any], score_type: str) -> float:
    scores = result.get("score") or []
    if not isinstance(scores, list):
        return 0.0
    for item in scores:
        if isinstance(item, dict) and item.get("type") == score_type:
            try:
                return float(item.get("value") or 0)
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def _result_dataset_id(result: Mapping[str, Any]) -> str:
    for field in ("q", "a", "sourceName"):
        value = str(result.get(field) or "")
        match = ROUTE_DATASET_ID_RE.search(value)
        if match:
            return match.group(1)
    return ""


def _profile_from_result(result: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    source_text = str(result.get("q") or result.get("a") or "")
    dataset_id = _result_dataset_id(result)
    if not dataset_id or not source_text:
        return None

    values: dict[str, str] = {}
    labels = {
        "知识库名称": "name",
        "目录路径": "path",
        "根目录": "rootFolder",
        "分类": "category",
        "知识库简介": "intro",
    }
    for line in source_text.splitlines():
        for label, key in labels.items():
            prefix = f"{label}："
            if line.startswith(prefix):
                values[key] = line[len(prefix):].strip()
                break

    values["datasetId"] = dataset_id
    values["contentText"] = source_text
    return values


def _route_by_rag(
    metadata: Mapping[str, Any],
    profiles: Mapping[str, Mapping[str, Any]],
) -> Optional[dict[str, Any]]:
    results = _search_router_index(metadata)
    candidates: list[dict[str, Any]] = []
    for result in results:
        dataset_id = _result_dataset_id(result)
        profile = profiles.get(dataset_id) or _profile_from_result(result)
        if not profile:
            continue
        candidates.append(
            {
                "datasetId": dataset_id,
                "name": profile.get("name", ""),
                "path": profile.get("path", ""),
                "embeddingScore": round(_result_score(result, "embedding"), 4),
                "fullTextScore": round(_result_score(result, "fullText"), 4),
            }
        )

    if not candidates:
        return None
    candidates.sort(key=lambda item: (-item["embeddingScore"], -item["fullTextScore"]))
    best = candidates[0]
    second = candidates[1] if len(candidates) > 1 else None
    score_ok = best["embeddingScore"] >= RAG_MIN_EMBEDDING_SCORE
    embedding_margin = (
        best["embeddingScore"] - second["embeddingScore"]
        if second
        else best["embeddingScore"]
    )
    margin_ok = embedding_margin >= RAG_MIN_EMBEDDING_MARGIN
    if not score_ok or not margin_ok:
        reasons = []
        if not score_ok:
            reasons.append("最高候选语义分数不足")
        if not margin_ok:
            reasons.append("前两名候选分数接近")
        return {
            "status": "fallback",
            "method": "rag",
            "datasetId": FASTGPT_DATASET_ID,
            "confidence": best["embeddingScore"],
            "embeddingMargin": round(embedding_margin, 4),
            "reason": "RAG " + "，".join(reasons) + "，进入待分类知识库",
            "candidates": candidates[:5],
        }

    return {
        "status": "matched",
        "method": "rag",
        "datasetId": best["datasetId"],
        "name": best["name"],
        "path": best["path"],
        "confidence": best["embeddingScore"],
        "embeddingMargin": round(embedding_margin, 4),
        "reason": "路由索引语义检索命中",
        "candidates": candidates[:5],
    }


def _route_dataset(
    metadata: Mapping[str, Any],
    profiles: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    explicit = _normalize(metadata.get("datasetId"))
    if explicit:
        return {
            "status": "explicit",
            "datasetId": str(metadata["datasetId"]).strip(),
            "confidence": 1.0,
            "reason": "请求显式指定 datasetId",
            "candidates": [],
        }

    ranked: list[tuple[float, Mapping[str, Any], list[str]]] = []
    for profile in profiles:
        score, reasons = _score_profile(metadata, profile)
        if score > 0:
            ranked.append((score, profile, reasons))
    ranked.sort(key=lambda item: (-item[0], _normalize(item[1].get("path"))))
    candidates = [
        {
            "datasetId": str(profile.get("datasetId")),
            "name": profile.get("name", ""),
            "path": profile.get("path", ""),
            "score": round(score, 2),
        }
        for score, profile, _ in ranked[:5]
    ]

    if ranked and ranked[0][0] >= MIN_MATCH_SCORE:
        best_score, best_profile, reasons = ranked[0]
        second_score = ranked[1][0] if len(ranked) > 1 else 0.0
        if second_score and best_score - second_score < MIN_SCORE_MARGIN:
            return {
                "status": "fallback",
                "datasetId": FASTGPT_DATASET_ID,
                "confidence": 0.0,
                "reason": "多个知识库得分接近，进入待分类知识库",
                "candidates": candidates,
            }
        return {
            "status": "matched",
            "datasetId": str(best_profile.get("datasetId")),
            "name": best_profile.get("name", ""),
            "path": best_profile.get("path", ""),
            "confidence": round(best_score / max(best_score + second_score, 1.0), 3),
            "reason": "; ".join(dict.fromkeys(reasons)) or "关键词命中",
            "candidates": candidates,
        }

    return {
        "status": "fallback",
        "datasetId": FASTGPT_DATASET_ID,
        "confidence": 0.0,
        "reason": "没有匹配到知识库画像，进入待分类知识库",
        "candidates": candidates,
    }


def _route_file(metadata: dict[str, Any]) -> dict[str, Any]:
    """Route via explicit ID, then the dedicated router RAG index."""
    if _normalize(metadata.get("datasetId")):
        explicit_result = _route_dataset(metadata, [])
        explicit_result["method"] = "explicit"
        return explicit_result

    rag_result = _route_by_rag(metadata, {})
    if rag_result:
        return rag_result

    return {
        "status": "fallback",
        "method": "rag",
        "datasetId": FASTGPT_DATASET_ID,
        "confidence": 0.0,
        "reason": "路由索引 RAG 未达到置信度阈值，进入待分类知识库",
        "candidates": [],
    }


def _filename_from_url(file_url: str) -> str:
    path_name = PurePosixPath(urlsplit(file_url).path).name
    return unquote(path_name).strip()


def _normal_filename(file_name: Optional[str], file_url: str) -> str:
    name = (file_name or "").strip()
    if not name:
        name = _filename_from_url(file_url)
    if not name:
        name = f"smartfix-{uuid.uuid4().hex}.bin"
    # 防止把路径作为文件名传给下游。
    name = PurePosixPath(name.replace("\\", "/")).name
    return name or f"smartfix-{uuid.uuid4().hex}.bin"


def _collection_id(payload: dict[str, Any]) -> Optional[str]:
    data = payload.get("data")
    if not isinstance(data, dict):
        
        return None
    collection_id = data.get("collectionId")
    return str(collection_id) if collection_id else None


def _encode_multipart_filename(filename: str) -> str:
    """按 FastGPT localFile 接口要求编码 multipart 的中文 filename。

    注意：只在发给 FastGPT 的 multipart 头中编码，工作流仍传原始中文文件名。
    """
    return quote(filename, safe="")


# ---------------------------------------------------------------------------
# SmartFix 下载
# ---------------------------------------------------------------------------
def _download_ticket_zip(date: Optional[str], token: str) -> bytes:
    url = f"{UPSTREAM_BASE_URL}{TICKET_ZIP_PATH}"
    body: dict[str, Any] = {"token": token}
    if date:
        body["date"] = date

    logger.info("下载工单 ZIP: date=%s", date or "前一天")
    with httpx.Client(
        timeout=HTTP_TIMEOUT_SECONDS,
        follow_redirects=True,
    ) as client:
        response = client.post(url, json=body)
        response.raise_for_status()
        content = response.content

    if not zipfile.is_zipfile(io.BytesIO(content)):
        text = content.decode("utf-8", errors="replace")[:500]
        if "5分钟" in text or "频繁" in text or '"code":429' in text:
            raise HTTPException(
                status_code=429,
                detail=f"SmartFix 接口限流：{text}",
            )
        raise HTTPException(
            status_code=502,
            detail=f"SmartFix 未返回 ZIP 文件：{text}",
        )
    return content


def _extract_pdfs(zip_bytes: bytes) -> list[tuple[str, bytes]]:
    files: list[tuple[str, bytes]] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = PurePosixPath(info.filename.replace("\\", "/")).name
            if not name or not name.lower().endswith(".pdf"):
                continue
            files.append((name, archive.read(info)))
    return files


def _extract_pdf_text(file_bytes: bytes) -> str:
    """Extract bounded text for routing while leaving the uploaded PDF intact."""
    try:
        reader = PdfReader(io.BytesIO(file_bytes), strict=False)
        chunks: list[str] = []
        total_chars = 0
        for index, page in enumerate(reader.pages):
            if index >= MAX_ROUTING_PDF_PAGES or total_chars >= MAX_ROUTING_PDF_TEXT_CHARS:
                break
            text = page.extract_text() or ""
            if not text:
                continue
            remaining = MAX_ROUTING_PDF_TEXT_CHARS - total_chars
            chunks.append(text[:remaining])
            total_chars += min(len(text), remaining)

        value = "\n".join(chunks).replace("\x00", " ")
        value = re.sub(r"[ \t]+", " ", value)
        value = re.sub(r"\n{3,}", "\n\n", value)
        return value.strip()[:MAX_ROUTING_PDF_TEXT_CHARS]
    except Exception as exc:
        # Scanned PDFs and malformed files still upload normally; they simply
        # use the filename-only route and can be reviewed in the fallback set.
        logger.warning("工单 PDF 文本提取失败，将仅使用文件名路由: %s", exc)
        return ""


# ---------------------------------------------------------------------------
# FastGPT 上传
# ---------------------------------------------------------------------------
def _upload_file_to_fastgpt(
    file_bytes: bytes,
    filename: str,
    dataset_id: str,
    api_key: str,
    training_type: str,
    chunk_size: int,
    parent_id: Optional[str],
) -> dict[str, Any]:
    filename = _normal_filename(filename, "")
    encoded_filename = _encode_multipart_filename(filename)
    content_type = (
        mimetypes.guess_type(filename)[0]
        or "application/octet-stream"
    )

    data_payload = {
        "datasetId": dataset_id,
        "parentId": parent_id or None,
        "trainingType": training_type,
        "chunkSize": chunk_size,
        "chunkSplitter": "",
        "qaPrompt": "",
        "metadata": {
            "source": "smartfix",
            "sourceFileName": filename,
        },
    }

    files = {
        "file": (encoded_filename, file_bytes, content_type),
        "data": (None, json.dumps(data_payload, ensure_ascii=False)),
    }
    url = f"{FASTGPT_BASE_URL}/api/core/dataset/collection/create/localFile"

    logger.info(
        "上传文件到 FastGPT: filename=%s content_type=%s datasetId=%s",
        filename,
        content_type,
        dataset_id,
    )
    with httpx.Client(
        timeout=HTTP_TIMEOUT_SECONDS,
        follow_redirects=True,
    ) as client:
        response = client.post(
            url,
            headers={"Authorization": api_key},
            files=files,
        )

    try:
        payload = response.json()
    except ValueError:
        payload = {"raw_text": response.text[:500]}

    if response.status_code >= 400:
        raise RuntimeError(
            f"FastGPT 上传失败 status={response.status_code} body={payload}"
        )
    if not isinstance(payload, dict):
        raise RuntimeError(f"FastGPT 返回格式异常：{payload}")
    if not _collection_id(payload):
        raise RuntimeError(f"FastGPT 未返回 collectionId：{payload}")
    return payload


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------
@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "fastgptBaseUrl": FASTGPT_BASE_URL,
        "datasetConfigured": bool(FASTGPT_DATASET_ID),
        "routerDatasetConfigured": bool(FASTGPT_ROUTER_DATASET_ID),
        "routerDatasetId": FASTGPT_ROUTER_DATASET_ID,
        "profileConfigured": bool(FASTGPT_ROUTER_DATASET_ID),
        "profileCount": 0,
        "profilesLazyLoaded": False,
        "autoRouteEnabled": bool(FASTGPT_ROUTER_DATASET_ID),
        "ragRouteEnabled": bool(FASTGPT_ROUTER_DATASET_ID),
        "profileSource": "FastGPT 路由索引 RAG",
        "profileLoadError": DATASET_PROFILE_LOAD_ERROR,
        "ticketFolderConfigured": bool(FASTGPT_PARENT_ID_TICKET),
        "knowledgeFolderConfigured": bool(FASTGPT_PARENT_ID_KB),
        "upstreamTokenConfigured": bool(UPSTREAM_TOKEN),
        "fastgptApiKeyConfigured": bool(FASTGPT_API_KEY),
    }


@app.post("/sync-tickets")
def sync_tickets(request: SyncTicketsRequest) -> JSONResponse:
    token = _required(request.token or UPSTREAM_TOKEN, "UPSTREAM_TOKEN")
    requested_dataset_id = (request.datasetId or "").strip() or None
    api_key = _fastgpt_api_key(request.apiKey)
    training_type = request.trainingType or DEFAULT_TRAINING_TYPE
    chunk_size = request.chunkSize or DEFAULT_CHUNK_SIZE

    try:
        zip_bytes = _download_ticket_zip(request.date, token)
        pdfs = _extract_pdfs(zip_bytes)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("准备工单文件失败")
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    if not pdfs:
        return JSONResponse(
            status_code=200,
            content={
                "success": 0,
                "failed": 0,
                "errors": [],
                "total": 0,
                "date": request.date or "前一天",
                "datasetId": requested_dataset_id or FASTGPT_DATASET_ID,
                "message": "ZIP 内未找到 PDF 文件",
            },
        )

    success = 0
    errors: list[dict[str, Any]] = []
    uploads: list[dict[str, Any]] = []
    for filename, file_bytes in pdfs:
        pdf_text = _extract_pdf_text(file_bytes)
        routing = _route_file(
            {
                "datasetId": requested_dataset_id,
                "fileName": filename,
                "sourceTitle": filename,
                "title": filename,
                "content": pdf_text,
            }
        )
        dataset_id = _dataset_id(routing.get("datasetId"))
        try:
            payload = _upload_file_to_fastgpt(
                file_bytes=file_bytes,
                filename=filename,
                dataset_id=dataset_id,
                api_key=api_key,
                training_type=training_type,
                chunk_size=chunk_size,
                parent_id=(
                    FASTGPT_PARENT_ID_TICKET
                    if routing["status"] == "fallback"
                    or dataset_id == FASTGPT_DATASET_ID
                    else None
                ),
            )
            logger.info("工单上传成功: %s -> %s", filename, _collection_id(payload))
            uploads.append(
                {
                    "filename": filename,
                    "datasetId": dataset_id,
                    "routing": routing,
                    "extractedTextChars": len(pdf_text),
                    "collectionId": _collection_id(payload),
                }
            )
            success += 1
        except Exception as exc:
            logger.exception("工单上传失败: %s", filename)
            errors.append(
                {
                    "filename": filename,
                    "datasetId": dataset_id,
                    "routing": routing,
                    "error": str(exc),
                }
            )

    return JSONResponse(
        status_code=200,
        content={
            "success": success,
            "failed": len(errors),
            "errors": errors,
            "total": len(pdfs),
            "date": request.date or "前一天",
            "datasetId": requested_dataset_id or FASTGPT_DATASET_ID,
            "uploads": uploads,
        },
    )


@app.post("/route-file")
def route_file(request: RouteFileRequest) -> JSONResponse:
    """Preview the dataset selected for a file without uploading it."""
    routing = _route_file(request.dict(exclude_none=True))
    return JSONResponse(status_code=200, content={"routing": routing})


@app.post("/proxy-file")
def proxy_file(request: ProxyFileRequest) -> JSONResponse:
    routing = _route_file(request.dict(exclude_none=True))
    dataset_id = _dataset_id(routing.get("datasetId"))
    api_key = _fastgpt_api_key(request.apiKey)
    filename = _normal_filename(request.fileName, request.fileUrl)
    training_type = request.trainingType or DEFAULT_TRAINING_TYPE
    chunk_size = request.chunkSize or DEFAULT_CHUNK_SIZE

    try:
        with httpx.Client(
            timeout=HTTP_TIMEOUT_SECONDS,
            follow_redirects=True,
        ) as client:
            response = client.get(request.fileUrl)
            response.raise_for_status()
            file_bytes = response.content
    except Exception as exc:
        logger.exception("下载远程文件失败: %s", request.fileUrl)
        raise HTTPException(
            status_code=502,
            detail=f"下载远程文件失败: {exc}",
        ) from exc

    try:
        payload = _upload_file_to_fastgpt(
            file_bytes=file_bytes,
            filename=filename,
            dataset_id=dataset_id,
            api_key=api_key,
            training_type=training_type,
            chunk_size=chunk_size,
            # A parentId belongs to one dataset.  The pending-review dataset
            # is root-level, so no cross-deployment folder ID is injected.
            parent_id=(
                request.parentId
                or (
                    FASTGPT_PARENT_ID_KB
                    if routing["status"] == "fallback"
                    or dataset_id == FASTGPT_DATASET_ID
                    else None
                )
            ),
        )
    except Exception as exc:
        logger.exception("知识附件上传失败: %s", filename)
        raise HTTPException(
            status_code=502,
            detail=f"上传 FastGPT 失败: {exc}",
        ) from exc

    return JSONResponse(
        status_code=200,
        content={
            "success": 1,
            "filename": filename,
            "datasetId": dataset_id,
            "routing": routing,
            "collectionId": _collection_id(payload),
            "raw": payload,
        },
    )


if __name__ == "__main__":
    import uvicorn

    logger.info("启动服务: 0.0.0.0:%s", PORT)
    uvicorn.run(app, host="0.0.0.0", port=PORT)

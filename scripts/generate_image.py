#!/usr/bin/env python
"""通过 ThetaIO OpenAI 兼容网关生成或编辑图片。

封装:
- 文生图: POST /images/generations
- 图生图: POST /images/edits

密钥必须放在技能外部,优先使用环境变量,也可以在脚本旁创建不提交的
scripts/config.local。本模块同时提供可复用的 generate_image() 函数,
供 batch_generate.py 调用。
"""

from __future__ import annotations

import argparse
import base64
import http.client
import io
import json
import os
import pathlib
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


DEFAULT_BASE_URL = "https://api.thetaio.tech/v1"
DEFAULT_MODEL = "gpt-image-2.6-flare"
DEFAULT_SIZE = "2048x2048"
NO_API_KEY_MARKER = "[NO_API_KEY]"
# 同步读超时: 多参考图/长提示词任务实测可达 190s 以上(3 参考图 138s、6 张 93s 起每张
# +10~15s、并发时更长), 180s 会把还在正常生成的长尾砍掉。默认给 8 分钟。
DEFAULT_TIMEOUT_SECONDS = 480
MODE_SYNC = "sync"
MODE_ASYNC = "async"
MODE_AUTO = "auto"
DEFAULT_MODE = MODE_SYNC
SUPPORTED_MODES = (MODE_AUTO, MODE_SYNC, MODE_ASYNC)
# 单次请求最多携带的参考图数量（含 mask 之外的输入图）。超过则直接报错。
#
# 注意：15 是 ThetaIO 自己设定的上限，不是模型能力上限。实际上一般 6~8 张
# 参考图就已经很多了；超过太多既拖慢出图（张数越多耗时越长），也更容易触发
# 上游风控。除非确有必要，不要贴着 15 张用。
MAX_REFERENCE_IMAGES = 15
ASYNC_POLL_INTERVAL_SECONDS = 4
ASYNC_MAX_WAIT_SECONDS = 900
# 上传前自动压缩参考图: 单张超过该字节数就压缩; 压完仍超 bundle 阈值时剩余的全部压缩。
# 网关会把整个请求体读进内存并放大数倍, 单请求体积过大会在并发时 OOM,
# 反过来拖慢所有请求, 所以请求体要尽量小。
AUTO_COMPRESS_BYTES = 2 * 1024 * 1024
AUTO_COMPRESS_BUNDLE_BYTES = 3 * 1024 * 1024
# JPEG 质量(保留原分辨率, 只去 alpha)。
AUTO_COMPRESS_QUALITY = 90
# 压缩格式: auto = 在无损 WebP 与 JPEG 之间按实际字节数取小者; 也可强制 webp / jpeg。
COMPRESS_FORMAT_AUTO = "auto"
COMPRESS_FORMATS = ("auto", "webp", "jpeg")
CONFIG_CANDIDATES = ("config.local", "config")
ENV_BASE_URL_KEYS = ("THETAIO_BASE_URL", "IMAGE_BASE_URL")
ENV_API_KEY_KEYS = ("THETAIO_API_KEY", "IMAGE_API_KEY", "OPENAI_API_KEY")
ENV_MODEL_KEYS = ("THETAIO_MODEL", "IMAGE_MODEL")


def load_key_value_config(path: pathlib.Path) -> dict[str, str]:
    """读取简单的 'key: value' 配置文件。"""
    if not path.exists():
        return {}

    parsed_config: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        parsed_config[key.strip()] = value.split("#", 1)[0].strip()
    return parsed_config


def first_env_value(keys) -> str | None:
    for key in keys:
        value = os.getenv(key)
        if value:
            return value
    return None


def find_config_path(explicit_path: str | None = None) -> pathlib.Path | None:
    if explicit_path:
        candidate = pathlib.Path(explicit_path).expanduser().resolve()
        if not candidate.exists():
            raise RuntimeError(f"config 文件不存在: {candidate}")
        return candidate

    script_dir = pathlib.Path(__file__).resolve().parent
    for filename in CONFIG_CANDIDATES:
        candidate = script_dir / filename
        if candidate.exists():
            return candidate
    return None


def load_runtime_config(config_path: str | None = None) -> tuple[str, str, str]:
    """返回 (base_url, api_key, model),密钥缺失时直接报错。"""
    selected_config_path = find_config_path(config_path)
    file_config = load_key_value_config(selected_config_path) if selected_config_path else {}

    base_url = first_env_value(ENV_BASE_URL_KEYS) or file_config.get("base_url") or DEFAULT_BASE_URL
    api_key = first_env_value(ENV_API_KEY_KEYS) or file_config.get("api_key")
    model = first_env_value(ENV_MODEL_KEYS) or file_config.get("model") or DEFAULT_MODEL

    if not api_key:
        raise RuntimeError(
            f"{NO_API_KEY_MARKER} 未找到 ThetaIO API Key。运行 scripts/setup.py 配置, "
            "或联系 ThetaIO 开通。"
        )

    return base_url.rstrip("/"), api_key, model


def normalize_size(size: str) -> str:
    """把尺寸归一化成网关要求的像素形式 `<宽>x<高>`。

    网关只接受像素尺寸, 传 `1K`/`2K`/`4K` 会直接 400(`图片尺寸无效`)。
    画幅比例也由宽高决定, 例如竖版 3:4 传 1536x2048。
    """
    cleaned = size.strip().lower().replace(" ", "")
    width, separator, height = cleaned.partition("x")
    if separator and width.isdigit() and height.isdigit():
        return f"{int(width)}x{int(height)}"
    raise RuntimeError(
        f"尺寸格式不对: {size!r}; 网关只接受像素尺寸, 例如 2048x2048(方图)、1536x2048(3:4 竖版)、1536x1024(3:2 横版)"
    )


def _load_pillow():
    """延迟导入 Pillow；未安装时返回 None,由调用方降级为不压缩。"""
    try:
        from PIL import Image, ImageOps  # noqa: PLC0415
    except ImportError:
        return None
    return Image, ImageOps


def _mime_for_path(path: pathlib.Path) -> str:
    return {
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
    }.get(path.suffix.lower(), "image/jpeg")


def _encode_image(raw: bytes, image_format: str) -> bytes | None:
    """按目标格式重编码(保留原分辨率),失败时返回 None。"""
    pillow = _load_pillow()
    if pillow is None:
        return None
    image_module, image_ops = pillow
    try:
        with image_module.open(io.BytesIO(raw)) as image:
            prepared = image_ops.exif_transpose(image)
            has_alpha = prepared.mode in {"RGBA", "LA"} or (
                prepared.mode == "P" and "transparency" in prepared.info
            )
            if image_format == "jpeg":
                if has_alpha:
                    background = image_module.new("RGB", prepared.size, (255, 255, 255))
                    background.paste(prepared.convert("RGBA"), mask=prepared.getchannel("A"))
                    prepared = background
                else:
                    prepared = prepared.convert("RGB")
                buffer = io.BytesIO()
                prepared.save(buffer, "JPEG", quality=AUTO_COMPRESS_QUALITY, optimize=True, subsampling=0)
                return buffer.getvalue()
            # 无损 WebP: 不降分辨率、不丢像素。截图 / 文字 / 线稿这类参考图通常比 JPEG
            # 更小, 也不会像 JPEG 那样在文字边缘糊掉。
            prepared = prepared.convert("RGBA" if has_alpha else "RGB")
            buffer = io.BytesIO()
            prepared.save(buffer, "WEBP", lossless=True, quality=100, method=4)
            return buffer.getvalue()
    except Exception:  # noqa: BLE001 - 压缩失败不应阻断生图,回退原图
        return None


def _pick_smallest(raw: bytes, path: pathlib.Path, compress_format: str):
    """保留原分辨率,在候选格式里取体积最小者;压不小或编码失败时返回原图。"""
    formats = ("webp", "jpeg") if compress_format == COMPRESS_FORMAT_AUTO else (compress_format,)
    best = None
    for image_format in formats:
        data = _encode_image(raw, image_format)
        if data is None:
            continue
        if best is None or len(data) < len(best[0]):
            suffix, mime = (".jpg", "image/jpeg") if image_format == "jpeg" else (".webp", "image/webp")
            best = (data, f"{path.stem}{suffix}", mime, image_format)
    if best is None or len(best[0]) >= len(raw):
        return raw, path.name, _mime_for_path(path), "原格式"
    return best


def _mb(byte_count: int) -> str:
    return f"{byte_count / 1048576:.1f}MB"


def _read_upload_part(field: str, path) -> dict:
    file_path = pathlib.Path(path)
    if not file_path.is_file():
        raise RuntimeError(f"文件不存在: {file_path}")
    return {
        "field": field,
        "path": file_path,
        "data": file_path.read_bytes(),
        "filename": file_path.name,
        "mime": _mime_for_path(file_path),
        "compressed": False,
    }


def _compress_part(part: dict, compress_format: str) -> None:
    """就地压缩一个上传部件; 压不小就保留原图。蒙版由调用方排除。"""
    original = len(part["data"])
    data, filename, mime, used = _pick_smallest(part["data"], part["path"], compress_format)
    part["compressed"] = True
    if data is part["data"]:
        print(f"  [压缩] {part['path'].name} 重编码未变小 ({_mb(original)}), 原样上传")
        return
    print(f"  [压缩] {part['path'].name} {_mb(original)} -> {_mb(len(data))} ({used})")
    part.update(data=data, filename=filename, mime=mime)


def build_multipart_body(payload, images, mask, auto_compress=True,
                         compress_format=COMPRESS_FORMAT_AUTO):
    parts = [_read_upload_part("image", path) for path in images]
    if mask:
        parts.append(_read_upload_part("mask", mask))
    if auto_compress:
        # 蒙版必须保留 PNG 透明通道, 永远不压缩。
        compressible = [part for part in parts if part["field"] != "mask"]
        bundle_before = sum(len(part["data"]) for part in parts)
        for part in compressible:
            if len(part["data"]) > AUTO_COMPRESS_BYTES:
                _compress_part(part, compress_format)
        bundle_after = sum(len(part["data"]) for part in parts)
        if bundle_after > AUTO_COMPRESS_BUNDLE_BYTES:
            for part in compressible:
                if not part["compressed"]:
                    _compress_part(part, compress_format)
            print(
                f"  [压缩] 请求体合计 {_mb(bundle_before)} -> "
                f"{_mb(sum(len(part['data']) for part in parts))}"
                f" (超过 {_mb(AUTO_COMPRESS_BUNDLE_BYTES)}, 全部压缩)"
            )

    boundary = f"----ThetaIO{uuid.uuid4().hex}"
    chunks = []
    for name, value in payload.items():
        chunks.extend([
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
            str(value).encode(),
            b"\r\n",
        ])
    for part in parts:
        chunks.extend([
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="{part["field"]}"; filename="{part["filename"]}"\r\n'.encode(),
            f"Content-Type: {part['mime']}\r\n\r\n".encode(),
            part["data"],
            b"\r\n",
        ])
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def list_available_models(config_path=None) -> list[str]:
    """查询网关实际可用的模型列表; 模型名以这里返回的 ID 为准, 不要凭记忆写。"""
    base_url, api_key, _ = load_runtime_config(config_path)
    request = urllib.request.Request(
        f"{base_url}/models",
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        method="GET",
    )
    payload = _http_json(request, 60)
    items = payload.get("data") if isinstance(payload, dict) else payload
    return [str(item["id"]) for item in items or [] if isinstance(item, dict) and item.get("id")]


def build_payload(model_id, prompt, size, quality, n, response_format):
    payload = {
        "model": model_id,
        "prompt": prompt,
        "size": normalize_size(size),
        "n": n,
        "response_format": response_format,
    }
    if quality:
        payload["quality"] = quality
    return payload


def resolve_request_mode(mode: str) -> str:
    """中转站的异步生图接口当前已关闭: auto / sync 都走同步, 只有显式 async 才走异步。

    异步链路要把图片从外网拉回来、写入存储桶, 再把链接作为响应返回,
    存储桶带宽和维护成本扛不住, 所以中转站把这条链路停了。默认同步。
    """
    return MODE_ASYNC if mode == MODE_ASYNC else MODE_SYNC


def build_request_once(base_url, api_key, payload, images, mask, endpoint_path,
                       auto_compress=True, compress_format=COMPRESS_FORMAT_AUTO):
    """构造一次 POST 请求; images 非空时走 multipart 编辑,否则走 JSON 生成。"""
    url = f"{base_url}{endpoint_path}"
    if images:
        body, content_type = build_multipart_body(
            payload, images, mask, auto_compress=auto_compress, compress_format=compress_format
        )
    else:
        body = json.dumps(payload).encode("utf-8")
        content_type = "application/json"
    return urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": content_type,
            "Accept": "application/json",
        },
        method="POST",
    )


def _http_json(request, timeout):
    """发送请求并解析 JSON; timeout 是**总时长上限**。

    urlopen 的 timeout 只是"每次读操作的间隔上限", 只要响应体断断续续到达就会
    不断重置, 总耗时可以远超设定值(实测出现过 665 秒)。这里改为真正的 deadline:
    从建连开始计算, 到点由看门狗线程 shutdown 底层 socket, 让阻塞中的读取立刻
    抛错, 保证"到时间一定终止"。
    """
    deadline = time.time() + timeout
    parts = urllib.parse.urlsplit(request.full_url)
    is_https = parts.scheme == "https"
    host = parts.hostname or ""
    port = parts.port or (443 if is_https else 80)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"

    headers = dict(request.header_items())
    body = request.data
    method = request.get_method()

    if is_https:
        conn = http.client.HTTPSConnection(
            host, port, timeout=timeout, context=ssl.create_default_context()
        )
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)

    expired = {"hit": False}

    def _abort() -> None:
        expired["hit"] = True
        current = conn.sock
        if current is not None:
            try:
                current.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    watchdog = threading.Timer(timeout, _abort)
    watchdog.daemon = True
    watchdog.start()
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        if response.status >= 400:
            detail = raw.decode("utf-8", errors="replace")
            try:
                detail = json.loads(detail).get("error", {}).get("message", detail)
            except (json.JSONDecodeError, AttributeError):
                pass
            raise RuntimeError(f"ThetaIO HTTP {response.status}: {detail}")
        return json.loads(raw.decode("utf-8"))
    except RuntimeError:
        raise
    except (OSError, http.client.HTTPException) as error:
        if expired["hit"] or time.time() >= deadline:
            raise TimeoutError(
                f"ThetaIO 请求超过总时长上限 {timeout:.0f} 秒, 已强制中止"
            ) from error
        raise RuntimeError(f"ThetaIO 连接失败: {error}") from error
    finally:
        watchdog.cancel()
        conn.close()


def request_image_sync(base_url, api_key, payload, images, mask, auto_compress=True,
                       compress_format=COMPRESS_FORMAT_AUTO, timeout=None):
    endpoint_path = "/images/edits" if images else "/images/generations"
    request = build_request_once(
        base_url, api_key, payload, images, mask, endpoint_path,
        auto_compress=auto_compress, compress_format=compress_format,
    )
    return _http_json(request, timeout or DEFAULT_TIMEOUT_SECONDS)


def request_image_async(base_url, api_key, payload, images, mask, auto_compress=True,
                        compress_format=COMPRESS_FORMAT_AUTO):
    """提交异步任务并轮询到完成,返回与同步接口同形的结果 (含 data[].url)。

    注意: 中转站当前已关闭异步链路, 这里只在接口重新开放后才用得上。
    """
    submit_path = "/images/edits/async" if images else "/images/generations/async"
    request = build_request_once(
        base_url, api_key, payload, images, mask, submit_path,
        auto_compress=auto_compress, compress_format=compress_format,
    )
    submitted = _http_json(request, DEFAULT_TIMEOUT_SECONDS)

    task_id = submitted.get("task_id") or submitted.get("id")
    poll_url = submitted.get("poll_url") or (f"/images/tasks/{task_id}" if task_id else "")
    if not task_id and not poll_url:
        raise RuntimeError(f"ThetaIO 异步提交失败: {json.dumps(submitted, ensure_ascii=False)[:300]}")
    if poll_url.startswith("/v1"):
        poll_url = poll_url[len("/v1"):]
    if not poll_url:
        raise RuntimeError("ThetaIO 异步提交未返回可轮询的任务地址")

    deadline = time.time() + ASYNC_MAX_WAIT_SECONDS
    while time.time() < deadline:
        time.sleep(ASYNC_POLL_INTERVAL_SECONDS)
        poll_request = urllib.request.Request(
            f"{base_url}{poll_url}",
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            method="GET",
        )
        task = _http_json(poll_request, 60)
        status = task.get("status")
        if status == "processing":
            continue
        if status == "completed":
            result = task.get("result")
            if isinstance(result, dict) and result.get("data"):
                return result
            raise RuntimeError(f"ThetaIO 异步完成但无图片数据: {json.dumps(task, ensure_ascii=False)[:300]}")
        error = task.get("error") or {}
        message = error.get("message") if isinstance(error, dict) else str(error)
        raise RuntimeError(f"ThetaIO 异步任务失败 (http={task.get('http_status')}): {message or status}")
    raise RuntimeError(f"ThetaIO 异步任务超时未完成 (task_id={task_id})")


def request_image(prompt, model, size, quality, n, response_format, images, mask,
                  config_path, mode=DEFAULT_MODE, verbose=True, auto_compress=True,
                  compress_format=COMPRESS_FORMAT_AUTO, timeout=None):
    base_url, api_key, config_model = load_runtime_config(config_path)
    model_id = model or config_model
    if not model_id:
        raise RuntimeError("未指定模型; 请通过 --model 或配置中的 model 提供")

    payload = build_payload(model_id, prompt, size, quality, n, response_format)
    use_async = resolve_request_mode(mode) == MODE_ASYNC
    if verbose:
        print(f"请求方式: {'异步 (提交后轮询)' if use_async else '同步'}")
    if use_async:
        try:
            return request_image_async(
                base_url, api_key, payload, images, mask,
                auto_compress=auto_compress, compress_format=compress_format,
            ), model_id
        except RuntimeError as exc:
            raise RuntimeError(
                f"{exc}\n提示: 中转站异步生图接口当前已关闭, 请改用默认的 --mode sync"
            ) from exc
    return request_image_sync(
        base_url, api_key, payload, images, mask,
        auto_compress=auto_compress, compress_format=compress_format, timeout=timeout,
    ), model_id


def save_result(result, output, response_format):
    """保存响应里的全部图片; 第 2 张起用 -2、-3 后缀,避免 --n 多张时白花钱只落一张。"""
    data = result.get("data") or []
    if not data:
        raise RuntimeError("ThetaIO 未返回图片数据")
    output_path = pathlib.Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    saved: list[pathlib.Path] = []
    for index, item in enumerate(data):
        target = output_path if index == 0 else output_path.with_name(
            f"{output_path.stem}-{index + 1}{output_path.suffix}"
        )
        if response_format == "b64_json" and item.get("b64_json"):
            target.write_bytes(base64.b64decode(item["b64_json"]))
        elif item.get("url"):
            try:
                with urllib.request.urlopen(item["url"], timeout=DEFAULT_TIMEOUT_SECONDS) as response:
                    target.write_bytes(response.read())
            except urllib.error.URLError as error:
                raise RuntimeError(f"图片下载失败: {error.reason}") from error
        else:
            raw_path = target.with_suffix(target.suffix + ".json")
            raw_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            raise RuntimeError(f"无法识别的图片响应; 原始响应已保存到 {raw_path}")
        saved.append(target)
    return saved


def generate_image(
    prompt: str,
    output: str | pathlib.Path,
    size: str = DEFAULT_SIZE,
    model: str | None = None,
    images: list[str | pathlib.Path] | None = None,
    mask: str | pathlib.Path | None = None,
    quality: str | None = None,
    n: int = 1,
    response_format: str = "b64_json",
    config_path: str | None = None,
    mode: str = DEFAULT_MODE,
    auto_compress: bool = True,
    compress_format: str = COMPRESS_FORMAT_AUTO,
    verbose: bool = True,
    timeout: float | None = None,
) -> pathlib.Path:
    """生成或编辑图片并返回第一张的输出路径,供脚本和批量任务复用。

    auto_compress=True 时, 单张 > 2MB 或整个请求体 > 3MB 的参考图会在上传前
    重编码为体积更小的格式(保留原分辨率), 显著缩小请求体, 避免并发时把网关内存打爆。
    --n 多张时第 2 张起按 -2、-3 后缀落盘, 返回值仍是第一张。
    """
    prompt_text = prompt.strip()
    if not prompt_text:
        raise RuntimeError("prompt 不能为空")
    if n < 1:
        raise RuntimeError("--n 必须至少为 1")
    image_paths = [str(path) for path in images] if images else None
    if image_paths and len(image_paths) > MAX_REFERENCE_IMAGES:
        raise RuntimeError(
            f"单次请求最多支持 {MAX_REFERENCE_IMAGES} 张参考图（ThetaIO 自定义上限），当前 {len(image_paths)} 张；"
            f"一般 6~8 张就足够了，请减少参考图或拆分为多个任务"
        )

    if verbose:
        kind = "图生图" if image_paths else "文生图"
        print(f"模式: {kind}")
        print(f"尺寸: {normalize_size(size)}")
        if image_paths:
            print(f"参考图: {len(image_paths)} 张")

    result, model_id = request_image(
        prompt_text, model, size, quality, n, response_format, image_paths, mask,
        config_path, mode=mode, verbose=verbose, auto_compress=auto_compress,
        compress_format=compress_format, timeout=timeout,
    )
    saved = save_result(result, output, response_format)
    if verbose:
        for path in saved:
            print(f"成功: {path} (model={model_id}, size={normalize_size(size)})")
    return saved[0]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ThetaIO 通用图片生成脚本")
    parser.add_argument("--prompt", help="图片提示词; 传 --list-models 时可省略")
    parser.add_argument("--output", help="输出图片路径; 不传时打印返回的图片 URL")
    parser.add_argument("--image", action="append", help="参考图路径; 可重复传入,传入后走图生图")
    parser.add_argument("--mask", help="可选透明 PNG 蒙版,用于局部编辑")
    parser.add_argument("--model", help=f"模型,默认 {DEFAULT_MODEL}(网关列表里的 ID); 其他兼容服务商可传对应模型名")
    parser.add_argument(
        "--size", default=DEFAULT_SIZE,
        help="像素尺寸 宽x高, 如 2048x2048(默认)、1536x2048(3:4 竖版); 不支持 1K/2K/4K",
    )
    parser.add_argument("--quality", help="可选质量参数,透传给网关")
    parser.add_argument("--n", type=int, default=1, help="生成数量,默认 1")
    parser.add_argument("--response-format", choices=("url", "b64_json"), default="b64_json")
    parser.add_argument("--config", help="可选 scripts/config.local 路径")
    parser.add_argument(
        "--mode", choices=SUPPORTED_MODES, default=DEFAULT_MODE,
        help="请求方式: sync(默认, 当前唯一可用)、auto(等同 sync)、async(中转站已关闭, 仅在重新开放后使用)",
    )
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS,
        help=(
            f"总时长上限秒数(含建连/等待/读完响应体), 默认 {DEFAULT_TIMEOUT_SECONDS:.0f}(8 分钟)。"
            "到点强制中止, 不会因为响应体断续到达而延长; 多附件本来就慢, 不要为了'快点报错'调低"
        ),
    )
    parser.add_argument(
        "--no-compress", action="store_true",
        help=(
            f"关闭上传前自动压缩(默认开启): 单张 > {AUTO_COMPRESS_BYTES // 1048576}MB "
            f"或请求体 > {AUTO_COMPRESS_BUNDLE_BYTES // 1048576}MB 时重编码为更小格式"
        ),
    )
    parser.add_argument(
        "--compress-format", choices=COMPRESS_FORMATS, default=COMPRESS_FORMAT_AUTO,
        help="压缩格式: auto(默认, 无损 WebP 与 JPEG 取小者)、webp、jpeg",
    )
    parser.add_argument(
        "--list-models", action="store_true",
        help="只查询网关当前可用的模型 ID, 不生成图片; 生图前先跑一次确认模型名",
    )
    parser.add_argument("--quiet", action="store_true", help="减少日志输出")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        if args.list_models:
            models = list_available_models(args.config)
            if not models:
                raise RuntimeError("网关没有返回任何可用模型")
            print("\n".join(models))
            return 0
        if not args.prompt:
            raise RuntimeError("缺少 --prompt; 只想看可用模型请用 --list-models")
        if args.output:
            generate_image(
                prompt=args.prompt,
                output=args.output,
                size=args.size,
                model=args.model,
                images=args.image,
                mask=args.mask,
                quality=args.quality,
                n=args.n,
                response_format=args.response_format,
                config_path=args.config,
                mode=args.mode,
                auto_compress=not args.no_compress,
                compress_format=args.compress_format,
                verbose=not args.quiet,
                timeout=args.timeout,
            )
        else:
            result, model_id = request_image(
                args.prompt, args.model, args.size, args.quality, args.n,
                args.response_format, args.image, args.mask, args.config,
                mode=args.mode, verbose=not args.quiet, auto_compress=not args.no_compress,
                compress_format=args.compress_format, timeout=args.timeout,
            )
            urls = [item["url"] for item in result.get("data", []) if item.get("url")]
            if urls:
                print("\n".join(urls))
            else:
                print(f"ThetaIO 返回图片数据 (model={model_id}); 传入 --output 可保存文件。")
        return 0
    except (RuntimeError, ValueError, OSError) as error:
        print(f"错误: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

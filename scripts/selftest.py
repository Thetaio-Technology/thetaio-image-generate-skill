#!/usr/bin/env python
"""离线自检: 上传前压缩阈值、蒙版跳过、请求方式、多张落盘。不联网、不调接口。

    python scripts/selftest.py
"""

from __future__ import annotations

import base64
import io
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import generate_image as g  # noqa: E402
from PIL import Image  # noqa: E402

PNG_1PX = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06"
    b"\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00"
    b"\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
).decode()


def make_padded_jpeg(path: pathlib.Path, total_bytes: int) -> bytes:
    """生成一个指定体积的 JPEG(尾部补零), 用来精确验证阈值, 不依赖压缩率。"""
    buffer = io.BytesIO()
    Image.effect_noise((64, 64), 16).convert("RGB").save(buffer, "JPEG", quality=80)
    raw = buffer.getvalue()
    raw += b"\x00" * (total_bytes - len(raw))
    path.write_bytes(raw)
    return raw


def body_of(images, mask=None, **kwargs):
    body, content_type = g.build_multipart_body(
        {"model": g.DEFAULT_MODEL, "prompt": "x"}, images, mask, **kwargs
    )
    assert "multipart/form-data" in content_type
    return body


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = pathlib.Path(tmp)

        small = tmp_dir / "small.jpg"
        small_raw = make_padded_jpeg(small, 300 * 1024)
        assert small_raw in body_of([small]), "300KB 的图不该被压缩"

        big = tmp_dir / "big.jpg"
        big_raw = make_padded_jpeg(big, 2200 * 1024)
        big_body = body_of([big])
        assert big_raw not in big_body, "单张超过 2MB 必须压缩"
        assert b"image/webp" in big_body or b"image/jpeg" in big_body

        mid_a = tmp_dir / "mid-a.jpg"
        mid_b = tmp_dir / "mid-b.jpg"
        mid_a_raw = make_padded_jpeg(mid_a, 1900 * 1024)
        mid_b_raw = make_padded_jpeg(mid_b, 1900 * 1024)
        bundle_body = body_of([mid_a, mid_b])
        assert mid_a_raw not in bundle_body and mid_b_raw not in bundle_body, \
            "单张都没超 2MB, 但请求体超 3MB 时必须全部压缩"

        mask = tmp_dir / "mask.png"
        mask_raw = b"\x89PNG\r\n\x1a\n" + b"\x00" * (2500 * 1024)
        mask.write_bytes(mask_raw)
        mask_body = body_of([small], mask=mask)
        assert mask_raw in mask_body, "蒙版必须保留原始 PNG 透明通道, 不能压缩"

        assert body_of([big], auto_compress=False) is not None
        assert big_raw in body_of([big], auto_compress=False), "--no-compress 必须原样上传"

        assert g.resolve_request_mode("sync") == g.MODE_SYNC
        assert g.resolve_request_mode("auto") == g.MODE_SYNC, "auto 已等同 sync"
        assert g.resolve_request_mode("async") == g.MODE_ASYNC
        assert g.DEFAULT_MODE == g.MODE_SYNC, "默认必须是同步"
        assert g.DEFAULT_MODEL == "gpt-image-2.6-flare", "默认模型必须是网关列表里的真实 ID"

        # 网关只接受像素尺寸, 1K/2K/4K 必须直接拒绝, 别静默映射成方图
        assert g.normalize_size("2048x2048") == "2048x2048"
        assert g.normalize_size("1536X2048") == "1536x2048"
        assert g.normalize_size(" 1200 x 1600 ") == "1200x1600"
        for bad in ("2K", "1k", "4K", "1024", "abc"):
            try:
                g.normalize_size(bad)
            except RuntimeError:
                continue
            raise AssertionError(f"{bad!r} 应该被拒绝")

        result = {"data": [{"b64_json": PNG_1PX}, {"b64_json": PNG_1PX}]}
        saved = g.save_result(result, tmp_dir / "raw" / "01.png", "b64_json")
        assert [p.name for p in saved] == ["01.png", "01-2.png"], "--n 多张必须全部落盘"

    print("selftest: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

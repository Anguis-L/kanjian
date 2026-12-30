"""分辨率—延迟基准测试。

回答一个具体问题：TDD §6 的"长边 ≤1280px、JPEG q80"是不是合理起点？
用同一张图在不同分辨率下各跑若干次，记录延迟与 prompt_tokens。
只测单次 Provider 请求，未计入拍摄、压缩、重试与语音播放。按 TEST §4.2 统计成功样本。

用法：
    python scripts/bench_latency.py                 # 默认 1280/960/640/480，每档 3 次
    python scripts/bench_latency.py --runs 5
"""

from __future__ import annotations

import argparse
import base64
import http.client
import io
import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from jsonschema import Draft202012Validator

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from kanjian.policy import check

SCHEMA = json.loads((REPO / "schemas" / "scene-result.schema.json").read_text(encoding="utf-8"))


def make_scene() -> object:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (1600, 1200), (210, 200, 185))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 820, 1600, 1200], fill=(140, 100, 65))
    d.rectangle([650, 600, 820, 820], fill=(245, 245, 245), outline=(120, 120, 120), width=4)
    d.ellipse([650, 570, 820, 630], fill=(250, 250, 250), outline=(120, 120, 120), width=4)
    try:
        from PIL import ImageFont

        font = ImageFont.truetype("msyh.ttc", 80)
    except OSError:
        font = None
    d.rectangle([110, 170, 590, 360], fill=(255, 255, 255), outline=(60, 60, 60), width=4)
    d.text((150, 215), "营业中", fill=(20, 20, 20), font=font)
    return img


def encode(img, long_edge: int, quality: int = 80) -> bytes:
    from PIL import Image

    w, h = img.size
    if max(w, h) > long_edge:
        scale = long_edge / max(w, h)
        img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def call(
    base_url: str, api_key: str, model: str, image_bytes: bytes, timeout: float
) -> tuple[float, dict]:
    b64 = base64.b64encode(image_bytes).decode("ascii")
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是视觉信息描述器，只描述可见内容，不给行动建议，"
                    "不判断安全，不输出精确距离。只返回符合 JSON Schema 的 JSON。"
                ),
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "描述场景 max_speech_chars=40"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/jpeg;base64," + b64},
                    },
                ],
            },
        ],
        "max_tokens": 600,
        "temperature": 0.2,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "scene_result", "schema": SCHEMA, "strict": False},
        },
    }
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode())
    return time.perf_counter() - t0, body


VALIDATOR = Draft202012Validator(SCHEMA)


@dataclass
class Samples:
    """每个尝试只落入一种结果，慢的成功样本也必须保留。"""

    times: list[float] = field(default_factory=list)
    tokens: list[int] = field(default_factory=list)
    failures: int = 0
    timeouts: int = 0
    degraded: int = 0

    def record(self, elapsed: float, body: dict) -> None:
        # 这是直连端点的严格契约测试，不做网关字段适配或第二次请求。
        try:
            choice = body["choices"][0]
            content = choice["message"]["content"]
            result = json.loads(content)
        except (KeyError, IndexError, TypeError, ValueError):
            self.failures += 1
            return
        if choice.get("finish_reason") not in ("stop", None) or not VALIDATOR.is_valid(result):
            self.failures += 1
            return
        verdict = check(result["speech_candidate"], max_chars=40)
        if not verdict.allowed or verdict.reason == "CLAUSE_STRIPPED":
            self.degraded += 1
            return
        self.times.append(elapsed)
        usage = body.get("usage")
        count = usage.get("prompt_tokens") if isinstance(usage, dict) else None
        if type(count) is int and count >= 0:
            self.tokens.append(count)

    def report(self) -> str:
        n = len(self.times)
        total = n + self.failures + self.timeouts + self.degraded

        # 三种非成功结果互斥，比例的分母都是总请求数。
        def rate(count: int) -> str:
            return f"{count} ({count / total:.1%})" if total else "0 (—)"

        stats = (
            f"成功 {n}/{total}  失败 {rate(self.failures)}  "
            f"超时 {rate(self.timeouts)}  降级 {rate(self.degraded)}"
        )
        if not n:
            return stats + "  无成功样本，延迟与 token 未知"
        ordered = sorted(self.times)
        # 高分位用最近秩法，少量样本时不向最大值之外外推。
        p95 = ordered[math.ceil(n * 0.95) - 1]
        p99 = ordered[math.ceil(n * 0.99) - 1]
        tokens = f"{statistics.median(self.tokens):g}" if self.tokens else "未知"
        return (
            f"{stats}  P50={statistics.median(ordered):.2f}s  P95={p95:.2f}s  "
            f"P99={p99:.2f}s  max={ordered[-1]:.2f}s  "
            f"prompt_tokens 中位数={tokens}（已知 {len(self.tokens)}/{n}）"
        )


def measure(
    base_url: str, api_key: str, model: str, data: bytes, timeout: float, runs: int
) -> Samples:
    samples = Samples()
    for _ in range(runs):
        try:
            elapsed, body = call(base_url, api_key, model, data, timeout)
        except TimeoutError:
            samples.timeouts += 1
        except urllib.error.URLError as exc:
            # urlopen 可直接抛出超时，也可能把连接超时包在 reason 中。
            if isinstance(exc.reason, TimeoutError) or getattr(exc, "code", None) in (408, 504):
                samples.timeouts += 1
            else:
                samples.failures += 1
        except (OSError, ValueError, http.client.HTTPException):
            # 不打印异常原文，避免把端点、密钥或原始模型回复带入报告。
            samples.failures += 1
        else:
            samples.record(elapsed, body)
    return samples


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--sizes", default="1280,960,640,480")
    ap.add_argument("--timeout", type=float, default=120.0)
    args = ap.parse_args()
    if args.runs < 1 or not math.isfinite(args.timeout) or args.timeout <= 0:
        ap.error("--runs 和 --timeout 必须为正数")
    try:
        sizes = [int(s) for s in args.sizes.split(",")]
    except ValueError:
        ap.error("--sizes 需要逗号分隔的整数")
    if any(not 2 <= size <= 1600 for size in sizes):
        ap.error("--sizes 超出合成图可缩放范围（2–1600）")

    try:
        from dotenv import load_dotenv
    except ImportError:
        pass
    else:
        load_dotenv(REPO / ".env")

    base_url = os.environ.get("KANJIAN_OPENAI_BASE_URL") or os.environ.get("OPENAI_BASE_URL")
    api_key = os.environ.get("KANJIAN_OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY")
    model = os.environ.get("KANJIAN_OPENAI_MODEL") or "auto/deepseek-v4.1-flash"
    if not base_url or not api_key:
        print("未配置端点，无法基准测试")
        return 1

    src = make_scene()
    print(f"model={model}  runs/size={args.runs}  timeout={args.timeout}s")
    print("单次 Provider 请求耗时，不含拍摄、压缩、重试与语音播放。")
    print("成功须通过原始 Schema 与播报策略。失败、超时、降级分开计数，均不计入分位数。")
    print("P50 取中位数，P95/P99 取最近秩。小样本的高分位可能等于最大值。")
    success = False
    for size in sizes:
        data = encode(src, size)
        samples = measure(base_url, api_key, model, data, args.timeout, args.runs)
        print(f"{size:>4}px  {len(data) / 1024:.1f} KiB  {samples.report()}")
        success |= bool(samples.times)

    print("目标（NFR-PERF-001）：P50 ≤ 2.0s，P95 ≤ 4.0s（成功样本口径）")
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())

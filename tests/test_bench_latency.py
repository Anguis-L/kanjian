"""单次 Provider 基准的统计口径（TEST §4.2 R-01）。全部离线。"""

from __future__ import annotations

import http.client
import json
import sys
import urllib.error
from pathlib import Path

import pytest

# scripts 不属于可安装的 Python 包，兼容从 pytest 命令直接运行。
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import bench_latency as bench


@pytest.fixture
def scene():
    fixtures = json.loads((bench.REPO / "schemas" / "fixtures.json").read_text(encoding="utf-8"))
    return fixtures["scene_result"]["valid"][0]["value"]


def reply(scene, reason="stop"):
    return {"choices": [{"finish_reason": reason, "message": {"content": json.dumps(scene)}}]}


def test_quantiles_keep_slow_successes_and_exclude_bad_responses(scene):
    samples = bench.Samples()
    for seconds in reversed(range(1, 101)):
        samples.record(seconds, reply(scene))
    for body in (
        None,
        {},
        {"choices": []},
        {"choices": [{"message": {"content": "{"}}]},
        reply({}),
        reply(scene, "length"),
        reply(scene, "content_filter"),
    ):
        samples.record(0.01, body)
    for text in ("", "正前方有一把椅子，可以走过去。"):
        samples.record(0.01, reply({**scene, "speech_candidate": text}))

    report = samples.report()
    assert "成功 100/109" in report
    assert "失败 7 (6.4%)" in report
    assert "降级 2 (1.8%)" in report
    assert "P50=50.50s" in report
    assert "P95=95.00s" in report
    assert "P99=99.00s" in report
    assert "max=100.00s" in report
    assert "prompt_tokens 中位数=未知" in report


def test_token_coverage_includes_zero_but_not_invalid_counts(scene):
    samples = bench.Samples()
    for count in (0, 17, None, -1, False, "99"):
        samples.record(1.2, {**reply(scene), "usage": {"prompt_tokens": count}})
    samples.record(0.1, {**reply({}), "usage": {"prompt_tokens": 120}})
    report = samples.report()
    assert "成功 6/7" in report
    assert "prompt_tokens 中位数=8.5（已知 2/6）" in report


def test_transport_errors_are_disjoint(monkeypatch, scene):
    outcomes = iter(
        [
            TimeoutError(),
            urllib.error.URLError(TimeoutError()),
            urllib.error.HTTPError("", 504, "", {}, None),
            urllib.error.HTTPError("", 429, "", {}, None),
            http.client.IncompleteRead(b""),
            ValueError(),
            (4.2, reply(scene)),
        ]
    )

    def request(*args):
        result = next(outcomes)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(bench, "call", request)
    samples = bench.measure("", "", "", b"", timeout=1, runs=7)
    assert samples.times == [4.2]
    assert "成功 1/7  失败 3 (42.9%)  超时 3 (42.9%)" in samples.report()
    assert "P95=4.20s  P99=4.20s" in samples.report()


def test_failed_sizes_still_print_without_response_details(monkeypatch, capsys):
    def fail(*args):
        raise TimeoutError("private details")

    monkeypatch.setattr(bench, "call", fail)
    monkeypatch.setenv("KANJIAN_OPENAI_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("KANJIAN_OPENAI_API_KEY", "unused")
    monkeypatch.setattr(sys, "argv", ["bench_latency", "--runs", "2", "--sizes", "640,480"])
    assert bench.main() != 0
    out = capsys.readouterr().out
    assert "640px" in out and "480px" in out
    assert out.count("成功 0/2") == out.count("超时 2 (100.0%)") == 2
    assert "P50=" not in out
    assert "private details" not in out


@pytest.mark.parametrize("args", [("--runs", "0"), ("--sizes", "1"), ("--timeout", "nan")])
def test_invalid_args_fail_before_requests(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["bench_latency", *args])
    with pytest.raises(SystemExit) as exc:
        bench.main()
    assert exc.value.code == 2

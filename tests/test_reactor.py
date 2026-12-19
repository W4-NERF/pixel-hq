"""Reactor metrics: non-finite samples, an idle cache and an unreachable Prometheus never break the snapshot."""
import json
import urllib.error

import pytest

from pixelhq import collect, config


@pytest.fixture
def cfg():
    settings = config.load()
    settings.update(prometheus_url="https://metrics.example", model_endpoint="", metrics_prefix="sample")
    return settings


def _vector(value, instance=None):
    return {"data": {"result": [{"metric": {"instance": instance} if instance else {}, "value": [0, value]}]}}


@pytest.mark.parametrize("value", ["NaN", "+Inf", "-Inf", "not-a-number", None])
def test_non_finite_or_malformed_samples_become_unknown_and_the_snapshot_stays_json(cfg, monkeypatch, value):
    monkeypatch.setattr(collect, "http_json", lambda url: _vector(value, "node-1"))
    reactor = collect.read_reactor(cfg)
    assert reactor["nodes"] == [] and reactor["srv"] is None
    json.dumps(reactor, allow_nan=False)  # what the HTTP response encoder requires


def test_finite_samples_next_to_nan_ones_are_kept(cfg, monkeypatch):
    def http_json(url):
        if "DCGM_FI_DEV_GPU_UTIL" in url:
            return _vector("NaN", "node-1")
        if "DCGM_FI_DEV_POWER_USAGE" in url:
            return _vector("231.6", "node-1")
        return _vector("NaN") if "time_to_first_token" in url else _vector("2")
    monkeypatch.setattr(collect, "http_json", http_json)
    reactor = collect.read_reactor(cfg)
    assert reactor["nodes"] == [{"id": "node-1", "power": 232}]
    assert reactor["srv"]["ttftP50"] is None and reactor["srv"]["running"] == 2.0
    json.dumps(reactor, allow_nan=False)


def test_an_idle_kv_cache_reading_of_zero_is_kept(cfg, monkeypatch):
    def http_json(url):
        if "kv_cache_usage_ratio" in url:
            return {"data": {"result": []}}
        if "kv_cache_usage_perc" in url:
            return _vector("0")
        if "gpu_cache_usage_perc" in url:
            raise AssertionError("0.0 is a reading, not a missing value")
        return {"data": {"result": []}}
    monkeypatch.setattr(collect, "http_json", http_json)
    assert collect.read_reactor(cfg)["srv"]["kv"] == 0.0


def test_an_unreachable_prometheus_is_asked_once_per_snapshot(cfg, monkeypatch):
    calls = []
    def unreachable(url):
        calls.append(url)
        raise urllib.error.URLError("Sample connection refused")
    monkeypatch.setattr(collect, "http_json", unreachable)
    reactor = collect.read_reactor(cfg)
    assert len(calls) == 1
    assert reactor == {"nodes": [], "model": None, "engine": "sample", "srv": None}


def test_a_failing_query_does_not_stop_the_other_queries(cfg, monkeypatch):
    calls = []
    def http_json(url):
        calls.append(url)
        if len(calls) == 1:
            raise urllib.error.HTTPError(url, 400, "Sample bad query", None, None)
        return _vector("3")
    monkeypatch.setattr(collect, "http_json", http_json)
    reactor = collect.read_reactor(cfg)
    assert len(calls) > 2 and reactor["srv"]["running"] == 3.0


@pytest.mark.parametrize("url", ["file:///etc/hostname", "ftp://files.example/x.json", "data:application/json,{}", "metrics.example/x", ""])
def test_only_http_and_https_urls_are_fetched(monkeypatch, url):
    monkeypatch.setattr(collect, "_OPENER", None)  # never reached: the scheme is refused before any connection
    with pytest.raises(ValueError, match="unsupported URL scheme"):
        collect.http_json(url)


class _Answer:
    def __init__(self, body):
        self.body, self.asked = body, []

    def open(self, url, timeout):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size):
        self.asked.append(size)
        return self.body[:size]


def test_an_answer_is_read_up_to_a_fixed_size_and_a_larger_one_is_refused(monkeypatch):
    small = _Answer(b'{"data": {"result": []}}')
    monkeypatch.setattr(collect, "_OPENER", small)
    assert collect.http_json("https://metrics.example/api/v1/query") == {"data": {"result": []}}
    assert small.asked == [collect.MAX_HTTP_BYTES + 1]
    monkeypatch.setattr(collect, "_OPENER", _Answer(b" " * (collect.MAX_HTTP_BYTES + 1)))
    with pytest.raises(ValueError, match="too large"):
        collect.http_json("https://metrics.example/api/v1/query")


def test_a_redirect_may_not_leave_http(monkeypatch):
    handler = collect._HttpOnlyRedirects()
    request = collect.urllib.request.Request("https://metrics.example/a")
    with pytest.raises(urllib.error.HTTPError):
        handler.redirect_request(request, None, 302, "Found", {}, "ftp://files.example/a")
    assert handler.redirect_request(request, None, 302, "Found", {}, "https://metrics.example/b") is not None


@pytest.mark.parametrize("instance", [["node-1"], {"a": 1}, 7, True])
def test_an_instance_label_that_is_not_text_counts_as_missing(cfg, monkeypatch, instance):
    def http_json(url):
        return {"data": {"result": [{"metric": {"instance": instance}, "value": [0, "5"]},
                                    {"metric": {"instance": "node-2"}, "value": [0, "9"]}]}}
    monkeypatch.setattr(collect, "http_json", http_json)
    reactor = collect.read_reactor(cfg)
    assert [node["id"] for node in reactor["nodes"]] == [None, "node-2"]  # like a sample without the label
    json.dumps(reactor, allow_nan=False)


@pytest.mark.parametrize("model, shown", [(["a"], None), ({"id": 1}, None), (5, None), ("m" * 500, "m" * 120)])
def test_the_model_name_is_text_of_bounded_length(cfg, monkeypatch, model, shown):
    cfg["model_endpoint"] = "https://models.example"
    def http_json(url):
        return {"data": [{"id": model}]} if url.endswith("/v1/models") else {"data": {"result": []}}
    monkeypatch.setattr(collect, "http_json", http_json)
    got = collect.read_reactor(cfg)["model"]
    assert got == shown or (shown and got.startswith("m" * 100) and len(got) <= 120)


def test_a_reactor_failure_becomes_a_warning_instead_of_a_failed_snapshot(cfg, monkeypatch):
    def broken(_cfg):
        raise TypeError("Sample unexpected shape")
    monkeypatch.setattr(collect, "read_reactor", broken)
    warnings = []
    assert collect.reactor_or_none(cfg, warnings) is None
    assert warnings == ["reactor: unavailable (TypeError)"]

"""Self-hosted OpenAI-compatible servers: endpoint, timeout, max_tokens, sampling, free pricing, records."""

import importlib
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import config_isolation  # noqa: F401 -- keeps main() away from the developer's .env
from baseagent.agent.workers import TurnBudget
from baseagent.config import load_harness_config
from baseagent.llm import Model, OpenAICompatModel
from baseagent.llm._common import (LOCAL_TIMEOUT_SECONDS, REMOTE_TIMEOUT_SECONDS, default_timeout, endpoint,
                                   is_local_endpoint)
from baseagent.tbench.runner import RunConfig
from baseagent.tbench.settings import AgentSettings

cli = importlib.import_module("baseagent.main")
GENERIC = ("API_KEY", "BASE_URL", "MODEL", "PROVIDER", "EXTRA_BODY", "TIMEOUT", "MAX_TOKENS", "GENERATION",
           "INPUT_CNY_PER_MILLION", "OUTPUT_CNY_PER_MILLION", "SYSTEM_MESSAGES", "REASONING")
TAILNET = "http://100.101.102.114:8401/v1"


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for prefix in ("BASEAGENT_LLM_", "DEEPSEEK_"):
        for name in GENERIC:
            monkeypatch.delenv(prefix + name, raising=False)


@pytest.fixture
def local_server(monkeypatch):
    monkeypatch.setenv("BASEAGENT_LLM_BASE_URL", TAILNET)
    monkeypatch.setenv("BASEAGENT_LLM_API_KEY", "local-key")
    monkeypatch.setenv("BASEAGENT_LLM_MODEL", "minicpm5")


@pytest.mark.parametrize("url, local", [
    ("http://127.0.0.1:8401/v1", True), ("http://localhost:8000/v1", True), ("http://[::1]:8000/v1", True),
    (TAILNET, True), ("http://100.64.0.1/v1", True), ("http://100.127.255.254/v1", True),
    ("http://192.168.1.20:8000/v1", True), ("http://10.0.0.5/v1", True),
    ("https://api.deepseek.com", False), ("https://100.128.0.1/v1", False), ("http://8.8.8.8/v1", False),
    ("not a url", False), (None, False)])
def test_local_endpoint_classification_and_default_timeout(url, local):
    assert is_local_endpoint(url) is local
    assert default_timeout(url) == (LOCAL_TIMEOUT_SECONDS if local else REMOTE_TIMEOUT_SECONDS)


def test_plain_http_only_for_loopback_and_tailnet():
    assert endpoint(TAILNET + "/") == TAILNET
    assert endpoint("http://127.0.0.1:8401/v1") == "http://127.0.0.1:8401/v1"
    for url in ("http://192.168.1.20:8000/v1", "http://100.128.0.1/v1", "http://example.com/v1"):
        with pytest.raises(ValueError):
            endpoint(url)


def test_model_timeout_defaults_by_endpoint_and_stays_configurable():
    assert Model("m", "k", TAILNET).timeout == LOCAL_TIMEOUT_SECONDS >= 300
    assert Model("m", "k", "https://api.example.com/v1").timeout == REMOTE_TIMEOUT_SECONDS
    assert Model("m", "k", TAILNET, timeout=900).timeout == 900
    assert Model("m", "k", TAILNET).client.timeout == LOCAL_TIMEOUT_SECONDS
    assert Model("m", "k", TAILNET).client.max_retries == 0


def test_openai_compat_model_accepts_tailnet_and_uses_the_local_timeout(monkeypatch):
    monkeypatch.setenv("LOCAL_KEY", "k")
    model = OpenAICompatModel("minicpm5", api_key_env="LOCAL_KEY", base_url=TAILNET)
    assert model.timeout == LOCAL_TIMEOUT_SECONDS
    assert OpenAICompatModel("m", api_key_env="LOCAL_KEY", base_url=TAILNET, timeout=45).timeout == 45


def test_environment_timeout_max_tokens_and_generation(monkeypatch, local_server):
    monkeypatch.setenv("BASEAGENT_LLM_TIMEOUT", "450")
    monkeypatch.setenv("BASEAGENT_LLM_MAX_TOKENS", "16384")
    monkeypatch.setenv("BASEAGENT_LLM_GENERATION", '{"temperature": 0.6, "top_p": 0.95}')
    monkeypatch.setenv("BASEAGENT_LLM_EXTRA_BODY", '{"chat_template_kwargs": {"enable_thinking": false}, "top_k": 20}')
    model = cli.initialize_model()
    assert model.timeout == 450.0 and model.max_tokens == 16384
    kwargs = model.request_kwargs([{"role": "user", "content": "hi"}])
    assert kwargs["max_tokens"] == 16384 and kwargs["temperature"] == 0.6 and kwargs["top_p"] == 0.95
    assert kwargs["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}, "top_k": 20}
    # A reservation cap still wins over the configured default.
    assert model.request_kwargs([{"role": "user", "content": "hi"}], max_completion_tokens=99)["max_tokens"] == 99
    # Explicit keyword arguments win over the environment.
    assert cli.initialize_model(timeout=12).timeout == 12
    record = cli.model_run_metadata()
    assert record == {"model": "minicpm5", "endpoint": TAILNET, "thinking": "off",
                      "extra_body": {"chat_template_kwargs": {"enable_thinking": False}, "top_k": 20},
                      "sampling": {"temperature": 0.6, "top_p": 0.95, "top_k": 20}, "max_tokens": 16384,
                      "request_timeout_sec": 450.0, "system_messages": "keep",
                      "reasoning_sent_back": True}
    assert "local-key" not in json.dumps(record)


def test_no_max_tokens_by_default_and_server_default_sampling(local_server):
    model = cli.initialize_model()
    assert "max_tokens" not in model.request_kwargs([{"role": "user", "content": "hi"}])
    assert model.timeout == LOCAL_TIMEOUT_SECONDS
    record = cli.model_run_metadata()
    assert record["sampling"] == "server_default" and record["thinking"] == "default"
    assert record["request_timeout_sec"] == LOCAL_TIMEOUT_SECONDS


@pytest.mark.parametrize("name, value", [("TIMEOUT", "0"), ("TIMEOUT", "inf"), ("TIMEOUT", "x"),
                                         ("MAX_TOKENS", "0"), ("MAX_TOKENS", "1.5"),
                                         ("GENERATION", "[]"), ("GENERATION", '{"top_k": 20}')])
def test_invalid_request_settings_rejected(monkeypatch, local_server, name, value):
    monkeypatch.setenv("BASEAGENT_LLM_" + name, value)
    with pytest.raises(ValueError, match="BASEAGENT_LLM_" + name):
        cli.model_configuration()


def test_request_settings_never_apply_to_deepseek(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    monkeypatch.setenv("BASEAGENT_LLM_TIMEOUT", "450")
    configuration = cli.model_configuration(provider="deepseek")
    assert "timeout" not in configuration and "max_tokens" not in configuration


@pytest.mark.parametrize("thinking, expected", [(True, "on"), (False, "off"), ("yes", "default"), (None, "default")])
def test_thinking_mode(thinking, expected):
    body = {"chat_template_kwargs": {"enable_thinking": thinking}} if thinking is not None else {}
    assert cli.thinking_mode(body) == expected


def test_budget_rates_cli_then_environment_then_default(monkeypatch, local_server):
    args = SimpleNamespace(provider=None, input_cny_per_million=None, output_cny_per_million=None)
    assert cli.budget_rates(args) == (Decimal("0.8"), Decimal(2))
    monkeypatch.setenv("BASEAGENT_LLM_INPUT_CNY_PER_MILLION", "0")
    monkeypatch.setenv("BASEAGENT_LLM_OUTPUT_CNY_PER_MILLION", "0")
    assert cli.budget_rates(args) == (0, 0)
    args.output_cny_per_million = "3"
    assert cli.budget_rates(args) == (0, 3)
    # The BASEAGENT_LLM_* prices never apply to another provider's namespace.
    assert cli.budget_rates(SimpleNamespace(provider="deepseek", input_cny_per_million=None,
                                            output_cny_per_million=None)) == (Decimal("0.8"), Decimal(2))
    monkeypatch.setenv("BASEAGENT_LLM_INPUT_CNY_PER_MILLION", "-1")
    with pytest.raises(ValueError):
        cli.budget_rates(args)


def test_free_model_never_trips_the_cny_cap():
    budget = TurnBudget(None, None, budget_cny="0.01", input_rate=0, output_rate=0)
    budget.charge(10_000_000, 10_000_000)
    budget.charge(0, 0, unknown=True)   # a call without reported usage costs nothing either
    assert budget.cost_cny == 0
    assert budget.admit_model(worker=False) is None and budget.admit_step(worker=False) is None
    paid = TurnBudget(None, None, budget_cny="0.01")
    paid.charge(10_000_000, 0)
    assert paid.admit_model(worker=False) == "budget_cny"
    with pytest.raises(ValueError):
        TurnBudget(None, None, input_rate=-1)


def test_cli_rejects_negative_price():
    with pytest.raises(SystemExit):
        cli.main(["--input-cny-per-million", "-1", "--list-tool-packages"])


def test_harness_config_prices_and_budget(tmp_path):
    path = tmp_path / "harness.json"
    path.write_text(json.dumps({"version": 1, "run": {"input_cny_per_million": 0, "output_cny_per_million": "0",
                                                      "budget_cny": "5"}}))
    assert load_harness_config(path) == {"input_cny_per_million": "0", "output_cny_per_million": "0",
                                         "budget_cny": "5"}
    for bad in ({"input_cny_per_million": -1}, {"budget_cny": 0}, {"output_cny_per_million": True}):
        path.write_text(json.dumps({"version": 1, "run": bad}))
        with pytest.raises(ValueError):
            load_harness_config(path)


def test_shipped_local_harness_config_is_valid():
    from pathlib import Path
    values = load_harness_config(Path(__file__).resolve().parents[1] / "examples" / "harness.minicpm5-local.json")
    window = values["compaction_window_tokens"] - values["compaction_reserve_tokens"] - values["compaction_safety_tokens"]
    # Compaction summarizes before the per-request byte cap starts dropping exchanges.
    assert window * 4 < values["max_context_bytes"]
    assert values["input_cny_per_million"] == values["output_cny_per_million"] == "0"


def test_tbench_free_pricing_and_context_limits_are_recorded():
    settings = AgentSettings.from_kwargs({"budget_cny": "1", "input_cny_per_million": "0", "output_cny_per_million": 0,
                                          "max_context_bytes": "150000", "max_tool_context_bytes": 16000})
    assert settings.input_cny_per_million == 0 and settings.max_context_bytes == 150000
    assert settings.as_kwargs()["input_cny_per_million"] == "0"
    for bad in ({"input_cny_per_million": "-1"}, {"max_context_bytes": 100}, {"budget_cny": "0"}):
        with pytest.raises(ValueError):
            AgentSettings.from_kwargs({"budget_cny": "1", **bad})
    limits = RunConfig(max_steps=60, max_tool_calls=200, max_context_bytes=150000).limits()
    assert limits == {"max_steps": 60, "max_model_calls": 60, "max_tool_calls": 200, "max_command_timeout_sec": 60,
                      "max_context_bytes": 150000, "max_tool_context_bytes": 4000, "safety_margin_sec": 15.0}


def test_plan_job_concurrency_limits_and_run_record():
    from applications.project_assistant.evaluation.terminal_bench import plan_job
    plan = plan_job("1", model="minicpm5", n_concurrent_trials=4, max_tool_calls=200,
                    agent_kwargs={"input_cny_per_million": "0", "output_cny_per_million": "0",
                                  "max_context_bytes": 150000, "max_tool_context_bytes": 16000},
                    model_settings={"model": "minicpm5", "thinking": "off"})
    config = plan["job_config"]
    assert config["n_concurrent_trials"] == 4
    assert config["agents"][0]["kwargs"]["max_tool_calls"] == 200
    assert config["agents"][0]["kwargs"]["input_cny_per_million"] == "0"
    record = plan["run_record"]
    assert record["n_concurrent_trials"] == 4 and record["model_settings"]["thinking"] == "off"
    assert record["limits"]["max_steps"] == 60 and record["limits"]["max_context_bytes"] == 150000
    with pytest.raises(ValueError):
        plan_job("1", n_concurrent_trials=0)
    with pytest.raises(ValueError):
        plan_job("1", agent_kwargs={"unknown": 1})


def test_plan_job_local_dataset_checkout_and_task_selection():
    from applications.project_assistant.evaluation.terminal_bench import load_subset, plan_job
    subset = load_subset()
    plan = plan_job("2", model="minicpm5", dataset_path="/data/tb2-subset18",
                    task_names=["cancel-async-tasks", "adaptive-rejection-sampler"])
    dataset = plan["job_config"]["datasets"][0]
    # Same tasks, subset order, from the local checkout instead of the GitHub registry.
    assert dataset == {"path": "/data/tb2-subset18", "task_names": ["adaptive-rejection-sampler", "cancel-async-tasks"]}
    assert plan["budget_cny_per_task"] == "1.0000"
    record = plan["run_record"]["dataset"]
    assert record["source"] == "local_checkout" and record["commit"] == subset["dataset_commit"]
    with pytest.raises(ValueError, match="not in the subset"):
        plan_job("2", task_names=["not-a-task"])


def test_single_system_merges_leading_and_marks_later_notices(monkeypatch, local_server):
    from baseagent.llm.model import HARNESS_NOTICE, single_system
    plain = [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}]
    assert single_system(plain) is plain
    messages = [{"role": "system", "content": "S"}, {"role": "system", "content": "omitted"},
                {"role": "user", "content": "U"}, {"role": "assistant", "content": "A"},
                {"role": "system", "content": "wrap up"}]
    assert single_system(messages) == [{"role": "system", "content": "S\n\nomitted"},
                                       {"role": "user", "content": "U"}, {"role": "assistant", "content": "A"},
                                       {"role": "user", "content": HARNESS_NOTICE + "wrap up"}]
    # Off by default; BASEAGENT_LLM_SYSTEM_MESSAGES=merge turns it on and is recorded.
    assert cli.initialize_model().request_kwargs(messages)["messages"] == messages
    monkeypatch.setenv("BASEAGENT_LLM_SYSTEM_MESSAGES", "merge")
    assert [m["role"] for m in cli.initialize_model().request_kwargs(messages)["messages"]] == [
        "system", "user", "assistant", "user"]
    assert cli.model_run_metadata()["system_messages"] == "merge"
    monkeypatch.setenv("BASEAGENT_LLM_SYSTEM_MESSAGES", "drop")
    with pytest.raises(ValueError, match="SYSTEM_MESSAGES"):
        cli.model_configuration()


def test_reasoning_drop_is_opt_in(monkeypatch, local_server):
    from types import SimpleNamespace
    from baseagent.llm.model import without_reasoning
    message = {"role": "assistant", "content": "391", "reasoning": "17*23 ..."}
    assert without_reasoning(message) == {"role": "assistant", "content": "391"}
    plain = {"role": "assistant", "content": "x"}
    assert without_reasoning(plain) is plain
    response = SimpleNamespace(choices=[SimpleNamespace(message=dict(message))],
                               usage=SimpleNamespace(prompt_tokens=5, completion_tokens=9, total_tokens=14,
                                                     completion_tokens_details=SimpleNamespace(reasoning_tokens=7)))
    model = cli.initialize_model()
    model.client.chat.completions.create = Mock(return_value=response)
    assert model.complete([{"role": "user", "content": "q"}]).to_dict()["message"]["reasoning"] == "17*23 ..."
    monkeypatch.setenv("BASEAGENT_LLM_REASONING", "drop")
    model = cli.initialize_model()
    model.client.chat.completions.create = Mock(return_value=response)
    result = model.complete([{"role": "user", "content": "q"}]).to_dict()
    assert "reasoning" not in result["message"] and result["reasoning_tokens"] == 7
    assert cli.model_run_metadata()["reasoning_sent_back"] is False

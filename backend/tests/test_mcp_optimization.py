import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_mcp_optimization_data import selected_pack
from test_optimization_engine import DeterministicModel

from app.mcp_optimization import availability, run_request
from app.mcp_optimization_data import prepare_pack_dataset
from app.optimization_engine import execute


def request_files(tmp_path, **updates):
    pack_path = tmp_path / "selected.json"
    pack_path.write_text(json.dumps(selected_pack(personal=True)))
    request = {
        "pack_path": str(pack_path),
        "seed": "Be helpful.",
        "objective": "Ground answers in the selected evidence.",
        "max_metric_calls": 12,
        "ollama_url": "http://127.0.0.1:11434",
        "model": "fixture-model",
        **updates,
    }
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps(request))
    return request_path, tmp_path / "result.json", pack_path


def test_invalid_job_records_actionable_error_without_overwriting_inputs(tmp_path):
    request, output, pack = request_files(tmp_path, max_metric_calls=1)
    before = pack.read_bytes()
    assert run_request(request, output) == 1
    result = json.loads(output.read_text())
    assert result["status"] == "failed"
    assert "at least" in result["error"]
    assert output.stat().st_mode & 0o777 == 0o600
    assert pack.read_bytes() == before
    assert run_request(request, pack) == 1
    assert pack.read_bytes() == before
    request_before = request.read_bytes()
    assert run_request(request, request) == 1
    assert request.read_bytes() == request_before


def test_remote_model_url_is_rejected_before_any_execution(tmp_path):
    request, output, _ = request_files(tmp_path, ollama_url="https://example.com")
    assert run_request(request, output) == 1
    assert "local HTTP Ollama" in json.loads(output.read_text())["error"]


@pytest.mark.skipif(not availability()["available"], reason="GEPA extra is not installed")
def test_real_gepa_uses_selected_cases_with_no_held_out_conversations_in_reflection():
    data = prepare_pack_dataset(selected_pack(personal=True))
    model = DeterministicModel()
    result = execute(
        seed="Be helpful.",
        objective="Ground answers.",
        dataset=data,
        max_metric_calls=12,
        model=model,
    )
    assert result["best_artifact"] == "Cite evidence and state uncertainty."
    # One held-out conversation of two tasks is below the minimum sample: no verdict.
    assert result["candidate_test_score"] > result["baseline_test_score"]
    assert result["improved"] is None
    assert result["improved_reason"] == "insufficient_test_examples"
    assert result["test_examples"] == 2
    assert result["promotion_performed"] is False
    assert model.reflections
    heldout = [case["question"] for case in data["splits"]["test"]]
    assert all(question not in prompt for prompt in model.reflections for question in heldout)


@pytest.mark.skipif(not availability()["available"], reason="GEPA extra is not installed")
def test_cli_runs_real_gepa_through_local_ollama_http_and_leaves_source_untouched(tmp_path):
    model, requests = DeterministicModel(), []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            prompt = body["messages"][-1]["content"]
            text = model(prompt, json_output=body.get("format") == "json")
            payload = json.dumps({"message": {"content": text}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        request, output, pack = request_files(
            tmp_path, ollama_url=f"http://127.0.0.1:{server.server_port}"
        )
        before = pack.read_bytes()
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.mcp_optimization",
                "--request",
                str(request),
                "--output",
                str(output),
            ],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stdout == "", "Optimization must not corrupt MCP stdio or leak trace text."
        result = json.loads(output.read_text())
        assert result["status"] == "completed"
        assert result["result"]["improved"] is None
        assert result["result"]["adoptable"] is False
        assert result["result"]["test_examples"] == 2
        assert result["result"]["promotion_performed"] is False
        assert result["dataset_summary"]["total_examples"] == 6
        assert result["dataset_summary"]["split_conversations"] == {
            "train": 1,
            "validation": 1,
            "test": 1,
        }
        assert requests and all(row["model"] == "fixture-model" for row in requests)
        assert pack.read_bytes() == before
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert not thread.is_alive()


def test_check_reports_real_optimizer_availability_without_model_request():
    completed = subprocess.run(
        [sys.executable, "-m", "app.mcp_optimization", "--check"],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0
    value = json.loads(completed.stdout)
    assert value["available"] is availability()["available"]
    assert value["model_execution"] == "local_ollama"


def test_a_malformed_request_is_reported_as_invalid(tmp_path):
    request, output, _ = request_files(tmp_path)
    body = json.loads(request.read_text())
    del body["model"]
    request.write_text(json.dumps(body))
    assert run_request(request, output) == 1
    result = json.loads(output.read_text())
    assert result["error"].startswith("Invalid optimization request")
    assert "diagnostics_path" not in result


@pytest.mark.skipif(not availability()["available"], reason="GEPA extra is not installed")
def test_unexpected_failure_keeps_a_private_redacted_traceback(tmp_path, monkeypatch):
    secret = "sk-" + "a1b2c3d4e5f6g7h8i9j0k1l2"

    def broken(**_):
        # A TypeError after parsing is a bug, not an invalid request.
        raise TypeError(f"unsupported operand while using {secret}")

    monkeypatch.setattr("app.optimization_engine.execute", broken)
    request, output, _ = request_files(tmp_path)
    assert run_request(request, output) == 1
    result = json.loads(output.read_text())
    assert result["error"].startswith("Optimization stopped unexpectedly")
    assert not result["error"].startswith("Invalid optimization request")
    relative = result["diagnostics_path"]
    assert relative == "result.diagnostics.txt" and not Path(relative).is_absolute()
    file = output.parent / relative
    assert file.stat().st_mode & 0o777 == 0o600
    text = file.read_text()
    assert text.startswith("exception_type: TypeError")
    assert "Traceback (most recent call last)" in text
    assert secret not in text and "[redacted:openai_key]" in text


@pytest.mark.skipif(not availability()["available"], reason="GEPA extra is not installed")
def test_preflight_rejects_an_insufficient_budget_before_any_run(tmp_path, capsys, monkeypatch):
    from app.mcp_optimization import main, preflight
    from app.optimization_engine import minimum_budget

    required = minimum_budget(prepare_pack_dataset(selected_pack(personal=True)))
    ok, _, _ = request_files(tmp_path, max_metric_calls=required)
    assert preflight(ok)["minimum_metric_calls"] == required
    low, _, _ = request_files(tmp_path, max_metric_calls=required - 1)
    monkeypatch.setattr(sys, "argv", ["app.mcp_optimization", "--preflight", "--request", str(low)])
    assert main() == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert f"at least {required} metric calls" in report["error"]

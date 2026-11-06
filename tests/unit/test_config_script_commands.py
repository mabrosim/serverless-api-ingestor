import importlib.util
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import create_autospec

import pytest

REPOSITORY_ROOT = Path(__file__).parents[2]
CONFIG_PATH = Path(__file__).parents[1] / "fixtures" / "config.yaml"
SCRIPT_PATH = REPOSITORY_ROOT / "scripts" / "config.py"
STACK = "serverless-api-ingestor-dev"


def cli_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment.pop("STACK_NAME", None)
    return environment


def cleanup_failure_environment(
    tmp_path: Path, smoke_response: dict[str, object]
) -> dict[str, str]:
    aws = tmp_path / "aws"
    aws.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "import os\n"
        "import sys\n"
        "from pathlib import Path\n"
        "\n"
        "if sys.argv[1:3] == ['cloudformation', 'describe-stacks']:\n"
        "    print(json.dumps({'Stacks': [{'Outputs': [\n"
        "        {'OutputKey': 'FunctionName', 'OutputValue': 'example-function'}\n"
        "    ]}]}))\n"
        "elif sys.argv[1:3] == ['lambda', 'invoke']:\n"
        "    Path(sys.argv[-1]).write_text(os.environ['SYNTHETIC_SMOKE_RESPONSE'])\n"
        "else:\n"
        "    raise SystemExit(f'Unexpected aws command: {sys.argv[1:]}')\n"
    )
    aws.chmod(0o755)
    tmp_path.joinpath("sitecustomize.py").write_text(
        "from pathlib import Path\n"
        "\n"
        "_unlink = Path.unlink\n"
        "\n"
        "def fail_smoke_cleanup(self, *args, **kwargs):\n"
        "    if self.name == '.smoke-response.json':\n"
        "        raise OSError('Synthetic cleanup failure')\n"
        "    return _unlink(self, *args, **kwargs)\n"
        "\n"
        "Path.unlink = fail_smoke_cleanup\n"
    )
    environment = cli_environment()
    environment.update(
        {
            "PATH": f"{tmp_path}{os.pathsep}{environment['PATH']}",
            "PYTHONPATH": str(tmp_path),
            "SYNTHETIC_SMOKE_RESPONSE": json.dumps(smoke_response),
        }
    )
    return environment


def load_config_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("config_script_commands", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load config script")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main_argv(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    monkeypatch.setattr(sys, "argv", [str(SCRIPT_PATH), action, str(CONFIG_PATH)])


def test_logs_uses_logical_resource_id_without_output_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_script = load_config_script()
    run = create_autospec(config_script.run, return_value="")
    output = create_autospec(
        config_script.output, side_effect=AssertionError("Logs queried physical output")
    )
    subprocess_run = create_autospec(
        config_script.subprocess.run, side_effect=AssertionError("Logs ran subprocess")
    )
    monkeypatch.setattr(config_script, "run", run)
    monkeypatch.setattr(config_script, "output", output)
    monkeypatch.setattr(config_script.subprocess, "run", subprocess_run)
    main_argv(monkeypatch, "logs")

    config_script.main()

    run.assert_called_once_with(
        ["sam", "logs", "--stack-name", STACK, "--name", "FetcherFunction", "--tail"]
    )
    output.assert_not_called()
    subprocess_run.assert_not_called()


def test_cli_rejects_removed_export_action() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "export", str(CONFIG_PATH)],
        check=False,
        capture_output=True,
        text=True,
        env=cli_environment(),
    )

    assert result.returncode == 2
    assert "invalid choice: 'export'" in result.stderr


@pytest.mark.parametrize(
    ("stack_name", "expected_stack"),
    [(None, STACK), ("ambient-conflict", "ambient-conflict")],
)
def test_cli_reports_missing_output_with_context_and_failure_exit(
    tmp_path: Path, stack_name: str | None, expected_stack: str
) -> None:
    aws = tmp_path / "aws"
    aws.write_text(
        "#!/usr/bin/env python3\n"
        'print(\'{"Stacks": [{"Outputs": [{"OutputKey": "Other", '
        '"OutputValue": "x"}]}]}\')\n'
    )
    aws.chmod(0o755)
    environment = cli_environment()
    if stack_name is not None:
        environment["STACK_NAME"] = stack_name
    environment["PATH"] = f"{tmp_path}{os.pathsep}{environment['PATH']}"

    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "smoke-test", str(CONFIG_PATH)],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )

    assert result.returncode == 1
    assert result.stderr == (
        f"ERROR: \"CloudFormation stack {expected_stack!r} has no output 'FunctionName'\"\n"
    )


def test_cli_reports_primary_smoke_failure_and_cleanup_note(tmp_path: Path) -> None:
    environment = cleanup_failure_environment(tmp_path, {"status": "error", "message": "synthetic"})

    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "smoke-test", str(CONFIG_PATH)],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )

    assert result.returncode == 1
    assert result.stderr == (
        "ERROR: Smoke test failed: {'status': 'error', 'message': 'synthetic'}\n"
        "Failed to remove smoke-test response: Synthetic cleanup failure\n"
    )
    assert "Traceback" not in result.stderr


def test_cli_reports_sole_cleanup_oserror_without_traceback(tmp_path: Path) -> None:
    environment = cleanup_failure_environment(tmp_path, {"status": "ok"})

    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "smoke-test", str(CONFIG_PATH)],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )

    assert result.returncode == 1
    assert result.stderr == "ERROR: Synthetic cleanup failure\n"
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("target", ["deploy", "smoke-test", "logs", "delete"])
def test_make_cloud_commands_ignore_config_override(target: str) -> None:
    outputs = []
    for override in ([], ["CONFIG=tests/fixtures/config.yaml"]):
        result = subprocess.run(
            ["make", "--no-print-directory", "--dry-run", target, *override],
            cwd=REPOSITORY_ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        outputs.append(result.stdout)
    assert outputs[0] == outputs[1]
    commands = [
        shlex.split(line)[1:] for line in outputs[1].splitlines() if "scripts/config.py" in line
    ]
    actions = ["validate", "package-check", "deploy"] if target == "deploy" else [target]
    assert commands == [["scripts/config.py", action, "config.yaml"] for action in actions]


def test_run_redacts_parameter_override_values_but_preserves_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_script = load_config_script()
    config = config_script.load(CONFIG_PATH)
    config["provider"]["base_url"] = "https://api.example.com"
    config["provider"]["options"]["site"] = "secret"
    command = [
        "sam",
        "deploy",
        "--parameter-overrides",
        *config_script.parameters(config),
        "--region",
        "us-east-1",
    ]
    calls: list[list[str]] = []

    def fake_run(actual_command: list[str], **_: object) -> object:
        calls.append(actual_command)
        return subprocess.CompletedProcess(actual_command, 0, stdout="", stderr="")

    monkeypatch.setattr(config_script.subprocess, "run", fake_run)

    config_script.run(command)

    assert calls == [command]
    logged = capsys.readouterr().out
    assert "ApiBaseUrl=<redacted>" in logged
    assert "ProviderOptionsJson=<redacted>" in logged
    assert "CredentialParameterName=<redacted>" in logged
    assert "AlarmNotificationTopicArn=<redacted>" in logged
    assert "--region us-east-1" in logged
    assert "api.example.com" not in logged
    assert "secret" not in logged


def test_run_redacts_failed_subprocess_command(monkeypatch: pytest.MonkeyPatch) -> None:
    config_script = load_config_script()
    secret = "super-secret-value"
    parameter = "/example/credential"
    config = config_script.load(CONFIG_PATH)
    config["provider"]["credential_parameter_name"] = parameter
    config["provider"]["options"]["site"] = secret
    command = [
        "sam",
        "deploy",
        "--parameter-overrides",
        *config_script.parameters(config),
    ]

    def fail_run(actual_command: list[str], **_: object) -> object:
        raise subprocess.CalledProcessError(1, actual_command)

    monkeypatch.setattr(config_script.subprocess, "run", fail_run)

    with pytest.raises(RuntimeError) as raised:
        config_script.run(command)

    message = str(raised.value)
    assert secret not in message
    assert parameter not in message
    assert "Command failed with exit code 1" in message
    assert "sam deploy --parameter-overrides" in message
    assert "CredentialParameterName=<redacted>" in message

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, create_autospec

import pytest

REPOSITORY_ROOT = Path(__file__).parents[2]
CONFIG_PATH = Path(__file__).parents[1] / "fixtures" / "config.yaml"
SCRIPT_PATH = REPOSITORY_ROOT / "scripts" / "config.py"
STACK = "serverless-api-ingestor-dev"


def load_config_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("config_script_actions", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load config script")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main_argv(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    monkeypatch.setattr(sys, "argv", [str(SCRIPT_PATH), action, str(CONFIG_PATH)])


def test_output_returns_requested_output_with_exact_cloudformation_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_script = load_config_script()
    run = create_autospec(
        config_script.run,
        return_value=json.dumps(
            {
                "Stacks": [
                    {
                        "Outputs": [
                            {"OutputKey": "Other", "OutputValue": "ignored"},
                            {"OutputKey": "FunctionName", "OutputValue": "example-function"},
                        ]
                    }
                ]
            }
        ),
    )
    monkeypatch.setattr(config_script, "run", run)

    assert config_script.output(STACK, "FunctionName") == "example-function"
    run.assert_called_once_with(
        [
            "aws",
            "cloudformation",
            "describe-stacks",
            "--stack-name",
            STACK,
            "--output",
            "json",
        ],
        capture=True,
    )


def test_output_missing_key_raises_documented_lookup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_script = load_config_script()
    monkeypatch.setattr(
        config_script,
        "run",
        Mock(
            return_value='{"Stacks": [{"Outputs": [{"OutputKey": "Other", "OutputValue": "x"}]}]}'
        ),
    )

    with pytest.raises(KeyError) as caught:
        config_script.output(STACK, "FunctionName")

    expected = f"CloudFormation stack {STACK!r} has no output 'FunctionName'"
    assert caught.value.args == (expected,)
    assert str(caught.value) == repr(expected)


def test_output_preserves_cloudformation_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    config_script = load_config_script()
    failure = RuntimeError("Synthetic describe-stacks failure")
    monkeypatch.setattr(config_script, "run", Mock(side_effect=failure))

    with pytest.raises(RuntimeError) as caught:
        config_script.output(STACK, "FunctionName")

    assert caught.value is failure


def test_smoke_test_wires_lookup_invocation_response_and_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_script = load_config_script()
    output = create_autospec(config_script.output, return_value="example-function")
    body = {"status": "ok", "written": 1, "duplicates": 0}

    def invoke(command: list[str], capture: bool = False) -> str:
        assert capture is False
        Path(command[-1]).write_text(json.dumps(body))
        return ""

    run = Mock(side_effect=invoke)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_script, "output", output)
    monkeypatch.setattr(config_script, "run", run)
    main_argv(monkeypatch, "smoke-test")

    config_script.main()

    output.assert_called_once_with(STACK, "FunctionName")
    run.assert_called_once_with(
        [
            "aws",
            "lambda",
            "invoke",
            "--function-name",
            "example-function",
            "--payload",
            "{}",
            ".smoke-response.json",
        ]
    )
    assert not tmp_path.joinpath(".smoke-response.json").exists()
    assert json.loads(capsys.readouterr().out) == body


def test_smoke_test_failure_response_is_reported_and_cleaned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_script = load_config_script()
    body = {"status": "error", "message": "synthetic"}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_script, "output", Mock(return_value="example-function"))
    monkeypatch.setattr(
        config_script,
        "run",
        Mock(
            side_effect=lambda command: tmp_path.joinpath(command[-1]).write_text(json.dumps(body))
        ),
    )
    main_argv(monkeypatch, "smoke-test")

    with pytest.raises(RuntimeError, match=r"^Smoke test failed:"):
        config_script.main()

    assert not tmp_path.joinpath(".smoke-response.json").exists()


def test_smoke_test_malformed_response_is_cleaned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_script = load_config_script()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_script, "output", Mock(return_value="example-function"))
    monkeypatch.setattr(
        config_script,
        "run",
        Mock(side_effect=lambda command: tmp_path.joinpath(command[-1]).write_text("{")),
    )
    main_argv(monkeypatch, "smoke-test")

    with pytest.raises(json.JSONDecodeError):
        config_script.main()

    assert not tmp_path.joinpath(".smoke-response.json").exists()


def test_smoke_test_invocation_failure_cleans_partial_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_script = load_config_script()
    failure = RuntimeError("Synthetic invoke failure")

    def invoke(command: list[str]) -> str:
        tmp_path.joinpath(command[-1]).write_text('{"status": "partial"}')
        raise failure

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_script, "output", Mock(return_value="example-function"))
    monkeypatch.setattr(config_script, "run", Mock(side_effect=invoke))
    main_argv(monkeypatch, "smoke-test")

    with pytest.raises(RuntimeError) as caught:
        config_script.main()

    assert caught.value is failure
    assert not tmp_path.joinpath(".smoke-response.json").exists()


def test_smoke_test_invocation_failure_survives_cleanup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_script = load_config_script()
    failure = RuntimeError("Synthetic invoke failure")
    cleanup_failure = OSError("Synthetic cleanup failure")

    def invoke(command: list[str]) -> str:
        tmp_path.joinpath(command[-1]).write_text('{"status": "partial"}')
        raise failure

    unlink = Mock(side_effect=cleanup_failure)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_script, "output", Mock(return_value="example-function"))
    monkeypatch.setattr(config_script, "run", Mock(side_effect=invoke))
    monkeypatch.setattr(config_script.Path, "unlink", unlink)
    main_argv(monkeypatch, "smoke-test")

    with pytest.raises(RuntimeError) as caught:
        config_script.main()

    assert caught.value is failure
    assert failure.__notes__ == ["Failed to remove smoke-test response: Synthetic cleanup failure"]
    unlink.assert_called_once_with(missing_ok=True)


def test_smoke_test_parse_failure_survives_cleanup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_script = load_config_script()
    cleanup_failure = OSError("Synthetic cleanup failure")
    unlink = Mock(side_effect=cleanup_failure)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_script, "output", Mock(return_value="example-function"))
    monkeypatch.setattr(
        config_script, "run", Mock(side_effect=lambda command: Path(command[-1]).write_text("{"))
    )
    monkeypatch.setattr(config_script.Path, "unlink", unlink)
    main_argv(monkeypatch, "smoke-test")

    with pytest.raises(json.JSONDecodeError) as caught:
        config_script.main()

    assert str(caught.value) == (
        "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"
    )
    assert caught.value.__notes__ == [
        "Failed to remove smoke-test response: Synthetic cleanup failure"
    ]
    unlink.assert_called_once_with(missing_ok=True)


def test_smoke_test_post_completion_interrupt_survives_cleanup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_script = load_config_script()
    interrupt = KeyboardInterrupt("Synthetic post-completion interrupt")
    smoke_test_completed = False

    def interrupt_after_completion(_: str) -> None:
        nonlocal smoke_test_completed
        smoke_test_completed = True
        raise interrupt

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_script, "output", Mock(return_value="example-function"))
    monkeypatch.setattr(
        config_script,
        "run",
        Mock(side_effect=lambda command: Path(command[-1]).write_text('{"status": "ok"}')),
    )
    monkeypatch.setattr(config_script, "print", interrupt_after_completion, raising=False)
    monkeypatch.setattr(config_script.Path, "unlink", Mock(side_effect=OSError("cleanup failure")))
    main_argv(monkeypatch, "smoke-test")

    with pytest.raises(KeyboardInterrupt) as caught:
        config_script.main()

    assert smoke_test_completed
    assert caught.value is interrupt
    assert interrupt.__notes__ == ["Failed to remove smoke-test response: cleanup failure"]


def test_smoke_test_sole_cleanup_failure_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_script = load_config_script()
    cleanup_failure = OSError("Synthetic cleanup failure")
    unlink = Mock(side_effect=cleanup_failure)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_script, "output", Mock(return_value="example-function"))
    monkeypatch.setattr(
        config_script,
        "run",
        Mock(side_effect=lambda command: Path(command[-1]).write_text('{"status": "ok"}')),
    )
    monkeypatch.setattr(config_script.Path, "unlink", unlink)
    main_argv(monkeypatch, "smoke-test")

    with pytest.raises(OSError) as caught:
        config_script.main()

    assert caught.value is cleanup_failure
    unlink.assert_called_once_with(missing_ok=True)


def test_smoke_test_lookup_failure_does_not_invoke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_script = load_config_script()
    failure = RuntimeError("Synthetic output lookup failure")
    run = create_autospec(config_script.run)
    monkeypatch.setattr(config_script, "output", Mock(side_effect=failure))
    monkeypatch.setattr(config_script, "run", run)
    main_argv(monkeypatch, "smoke-test")

    with pytest.raises(RuntimeError) as caught:
        config_script.main()

    assert caught.value is failure
    run.assert_not_called()


def test_delete_requires_exact_stack_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    config_script = load_config_script()
    confirm = Mock(return_value=STACK)
    run = create_autospec(config_script.run)
    monkeypatch.setattr("builtins.input", confirm)
    monkeypatch.setattr(config_script, "run", run)
    main_argv(monkeypatch, "delete")

    config_script.main()

    confirm.assert_called_once_with(f"Type stack name '{STACK}' to delete it: ")
    run.assert_called_once_with(["sam", "delete", "--stack-name", STACK, "--no-prompts"])


@pytest.mark.parametrize("answer", ["", STACK + " ", STACK.upper(), STACK[:-1]])
def test_delete_rejects_any_nonexact_confirmation(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    config_script = load_config_script()
    run = create_autospec(config_script.run)
    monkeypatch.setattr("builtins.input", Mock(return_value=answer))
    monkeypatch.setattr(config_script, "run", run)
    main_argv(monkeypatch, "delete")

    with pytest.raises(RuntimeError, match=r"^Deletion cancelled$"):
        config_script.main()

    run.assert_not_called()

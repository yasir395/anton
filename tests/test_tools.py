import sys

import pytest

from src.agents import tools

PRINT_CWD = f'"{sys.executable}" -c "import os; print(os.getcwd())"'


def shell(tmp_path):
    (tmp_path / "orders").mkdir()
    return tools.ServiceShell(tmp_path, {"orders": [PRINT_CWD]})


def test_service_shell_runs_from_the_services_folder(tmp_path):
    output = shell(tmp_path).run("orders", PRINT_CWD)

    assert output.startswith("exit 0")
    assert str(tmp_path / "orders") in output


def test_service_shell_accepts_added_arguments(tmp_path):
    assert (
        shell(tmp_path).run("orders", f"{PRINT_CWD} extra").startswith("exit 0")
    )


@pytest.mark.parametrize(
    ("service", "command", "error"),
    [
        ("billing", PRINT_CWD, "unknown service billing"),
        ("orders", "git push", "not allowed"),
        ("orders", f"{PRINT_CWD} ; git push", "shell operators"),
        ("orders", f"{PRINT_CWD} && git push", "shell operators"),
    ],
)
def test_service_shell_refuses_other_commands(
    tmp_path, service, command, error
):
    with pytest.raises(tools.ToolError, match=error):
        shell(tmp_path).run(service, command)

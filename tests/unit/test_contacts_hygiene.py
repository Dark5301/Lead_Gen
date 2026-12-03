import ast
from pathlib import Path

from leadgen.clients.qdrant import LeadPointPayload

_SRC = Path(__file__).resolve().parents[2] / "src" / "leadgen"
EXPECTED_PAYLOAD_FIELDS = frozenset(
    {
        "lead_id",
        "domain",
        "company_name",
        "ai_readiness_score",
        "estimated_tech_maturity",
        "needs_automation",
        "prompt_version",
    }
)
_CONTACT_FILES = [
    *sorted((_SRC / "clients" / "contacts").glob("*.py")),
    _SRC / "services" / "contacts.py",
    _SRC / "db" / "repositories" / "contacts.py",
    _SRC / "workers" / "tasks" / "contacts.py",
    _SRC / "api" / "v1" / "contacts.py",
]


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def test_get_secret_value_only_at_the_client_build_boundary() -> None:
    for path in _CONTACT_FILES:
        for node in ast.walk(_tree(path)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get_secret_value"
            ):
                assert path.name == "hunter.py", f"{path} calls get_secret_value()"


def test_no_logger_exception_or_exc_info_in_contact_modules() -> None:
    for path in [*_CONTACT_FILES, _SRC / "workers" / "stage.py"]:
        for node in ast.walk(_tree(path)):
            if isinstance(node, ast.Call):
                assert not (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "exception"
                ), f"{path} uses .exception()"
                for keyword in node.keywords:
                    assert keyword.arg != "exc_info", f"{path} uses exc_info"


def test_every_upstream_error_raise_in_contact_client_uses_from_none() -> None:
    for path in (_SRC / "clients" / "contacts").glob("*.py"):
        for node in ast.walk(_tree(path)):
            if not isinstance(node, ast.Raise) or node.exc is None:
                continue
            raised = node.exc
            names = {
                n.func.id
                for n in ast.walk(raised)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            }
            if names & {"_upstream", "_malformed", "UpstreamError"}:
                where = f"{path}:{node.lineno} raise UpstreamError without 'from None'"
                assert isinstance(node.cause, ast.Constant), where
                assert node.cause.value is None, where


def test_stage_contacts_terminal_raise_has_no_cause() -> None:
    tree = _tree(_SRC / "workers" / "stage.py")
    contact_raises = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Raise)
        and isinstance(n.cause, ast.Constant)
        and n.cause.value is None
    ]
    assert contact_raises


def test_lead_point_payload_fields_are_unchanged() -> None:
    assert set(LeadPointPayload.model_fields) == EXPECTED_PAYLOAD_FIELDS


def test_contact_task_module_has_no_sqlalchemy_or_task_imports() -> None:
    for node in ast.walk(_tree(_SRC / "workers" / "tasks" / "contacts.py")):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            assert not node.module.startswith("sqlalchemy")
            assert not node.module.startswith("leadgen.workers.tasks")

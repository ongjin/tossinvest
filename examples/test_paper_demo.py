import runpy
import tempfile
from pathlib import Path


def test_paper_demo_removes_temp_audit_and_keeps_token_private(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    runpy.run_path(str(Path(__file__).with_name("mcp_paper_demo.py")), run_name="__main__")
    output = capsys.readouterr().out
    assert "FILLED" in output and "invalid-confirmation" in output
    assert "token=" not in output
    assert not list(tmp_path.iterdir())

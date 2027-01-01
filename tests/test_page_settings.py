import tomllib

from conftest import ROOT


def test_the_public_page_hides_tracebacks_and_keeps_requests_small():
    config = tomllib.loads((ROOT / ".streamlit" / "config.toml").read_text(encoding="utf-8"))
    assert config["client"]["showErrorDetails"] == "none"
    assert config["browser"]["gatherUsageStats"] is False
    assert config["server"]["maxUploadSize"] == 1 and config["server"]["maxMessageSize"] == 10
    assert "enableXsrfProtection" not in config["server"] and "enableCORS" not in config["server"]   # both on by default

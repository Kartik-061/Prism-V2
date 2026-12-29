"""Security, credential-suppression, and session pacing tests for Angel One adapter (Task 3)."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any

import logzero
import pyotp
import pytest

from prism_v2.market_data.angel_one import (
    AngelOneQuoteClient,
    BrokerCredentials,
    suppress_broker_loggers,
)
from prism_v2.market_data.contracts import CredentialConfigError


def test_importing_market_data_does_not_eagerly_import_smartconnect() -> None:
    # Ensure SmartApi.smartConnect is only imported lazily when building a live session.
    assert "SmartApi.smartConnect" not in sys.modules


def test_broker_credentials_repr_redacts_secrets() -> None:
    creds = BrokerCredentials(
        api_key="DUMMY_API_KEY_999",
        client_code="CLIENT01",
        pin="4321",
        totp_key=pyotp.random_base32(),
    )
    rendered = repr(creds) + str(creds)
    assert "DUMMY_API_KEY_999" not in rendered
    assert "4321" not in rendered
    assert creds.totp_key not in rendered
    assert "CLIENT01" in rendered


def test_credential_discovery_prefers_explicit_then_project_then_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    totp_secret = pyotp.random_base32()
    project_cfg = tmp_path / "config" / "broker_angel_one.json"
    project_cfg.parent.mkdir(parents=True)
    project_cfg.write_text(
        json.dumps(
            {
                "API_KEY": "PROJECT_KEY",
                "CLIENT_CODE": "PROJ1",
                "PIN": "1111",
                "TOTP_KEY": totp_secret,
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("ANGEL_API_KEY", "ENV_KEY")
    monkeypatch.setenv("ANGEL_CLIENT_CODE", "ENV1")
    monkeypatch.setenv("ANGEL_PIN", "2222")
    monkeypatch.setenv("ANGEL_TOTP_KEY", totp_secret)

    client_proj = AngelOneQuoteClient(
        project_root=tmp_path,
        allow_sibling_config=False,
        auto_connect=False,
    )
    assert client_proj.credentials is not None
    assert client_proj.credentials.client_code == "PROJ1"

    explicit_cfg = tmp_path / "custom_broker.json"
    explicit_cfg.write_text(
        json.dumps(
            {
                "api_key": "EXPLICIT_KEY",
                "client_code": "EXP1",
                "pin": "9999",
                "totp_secret": totp_secret,
            }
        ),
        encoding="utf-8",
    )
    client_exp = AngelOneQuoteClient(
        project_root=tmp_path,
        config_path=explicit_cfg,
        allow_sibling_config=False,
        auto_connect=False,
    )
    assert client_exp.credentials is not None
    assert client_exp.credentials.client_code == "EXP1"


def test_malformed_credential_file_raises_sanitized_error(tmp_path: Path) -> None:
    bad_cfg = tmp_path / "config" / "broker_angel_one.json"
    bad_cfg.parent.mkdir(parents=True)
    bad_cfg.write_text("{not valid json", encoding="utf-8")

    with pytest.raises(CredentialConfigError) as exc_info:
        AngelOneQuoteClient(
            project_root=tmp_path,
            allow_sibling_config=False,
            auto_connect=False,
        )
    assert exc_info.value.code == "CREDENTIAL_CONFIG_ERROR"


def test_non_string_pin_bool_api_key_or_invalid_base32_totp_rejected(tmp_path: Path) -> None:
    for bad_payload in (
        {"API_KEY": True, "CLIENT_CODE": "C1", "PIN": "0123", "TOTP_KEY": pyotp.random_base32()},
        {"API_KEY": "KEY1", "CLIENT_CODE": "C1", "PIN": 123, "TOTP_KEY": pyotp.random_base32()},
        {"API_KEY": "KEY1", "CLIENT_CODE": "C1", "PIN": "0123", "TOTP_KEY": "NOT-BASE32!"},
    ):
        cfg = tmp_path / "bad_creds.json"
        cfg.write_text(json.dumps(bad_payload), encoding="utf-8")
        with pytest.raises(CredentialConfigError):
            AngelOneQuoteClient(
                project_root=tmp_path,
                config_path=cfg,
                allow_sibling_config=False,
                auto_connect=False,
            )


def test_smartconnect_init_rearming_logzero_logfile_is_neutralized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    secret_api_key = "REARM_SECRET_KEY_123"
    secret_pin = "0456"
    secret_totp = pyotp.random_base32()
    secret_jwt = "eyJhbGciOiJIUzI1NiJ9.REARM_JWT.SIG"

    class RearmingSmartConnect:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key
            log_dir = tmp_path / "logs" / "2026-12-26"
            log_dir.mkdir(parents=True, exist_ok=True)
            logzero.logfile(str(log_dir / "app.log"), loglevel=logging.ERROR)

        def generateSession(self, clientCode: str, password: str, totp: str) -> dict[str, Any]:
            logzero.logger.error(
                "Error headers api_key=%s pin=%s totp=%s jwt=%s",
                self.api_key,
                password,
                totp,
                secret_jwt,
            )
            return {"status": False, "message": "Rejected"}

        def getfeedToken(self) -> str:
            return ""

        def ltpData(
            self, exchange: str, tradingsymbol: str, symboltoken: str
        ) -> dict[str, Any]:
            return {"status": False}

        def getMarketData(
            self, mode: str, exchangeTokens: dict[str, list[str]]
        ) -> dict[str, Any]:
            return {"status": False}

        def getCandleData(self, historicDataParams: dict[str, Any]) -> dict[str, Any]:
            return {"status": False}

        def searchScrip(self, exchange: str, searchscrip: str) -> dict[str, Any]:
            return {"status": True, "data": []}

    cfg = tmp_path / "config" / "broker_angel_one.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        json.dumps(
            {
                "API_KEY": secret_api_key,
                "CLIENT_CODE": "C777",
                "PIN": secret_pin,
                "TOTP_KEY": secret_totp,
            }
        ),
        encoding="utf-8",
    )

    from prism_v2.market_data import angel_one as ao_mod

    monkeypatch.setitem(
        sys.modules,
        "SmartApi",
        type("FakeSmartApiMod", (), {"SmartConnect": RearmingSmartConnect}),
    )
    client = AngelOneQuoteClient(
        project_root=tmp_path,
        allow_sibling_config=False,
        smart_connect_factory=lambda key: ao_mod._create_smart_connect(key),
        auto_connect=True,
    )
    assert client.is_connected is False
    assert client.auth_token is None
    assert client.feed_token is None
    log_file = tmp_path / "logs" / "2026-12-26" / "app.log"
    if log_file.exists():
        content = log_file.read_text(encoding="utf-8")
        for s in (secret_api_key, secret_pin, secret_totp, secret_jwt):
            assert s not in content


def test_failed_reconnect_clears_stale_tokens(tmp_path: Path) -> None:
    calls = [0]

    class FlakySession:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key

        def generateSession(self, clientCode: str, password: str, totp: str) -> dict[str, Any]:
            calls[0] += 1
            if calls[0] == 1:
                return {"status": True, "data": {"jwtToken": "Bearer SECRET_OLD_JWT"}}
            return {"status": False, "message": "Expired"}

        def getfeedToken(self) -> str:
            return "SECRET_OLD_FEED"

        def ltpData(
            self, exchange: str, tradingsymbol: str, symboltoken: str
        ) -> dict[str, Any]:
            return {"status": False}

        def getMarketData(
            self, mode: str, exchangeTokens: dict[str, list[str]]
        ) -> dict[str, Any]:
            return {"status": False}

        def getCandleData(self, historicDataParams: dict[str, Any]) -> dict[str, Any]:
            return {"status": False}

        def searchScrip(self, exchange: str, searchscrip: str) -> dict[str, Any]:
            return {"status": True, "data": []}

    cfg = tmp_path / "config" / "broker_angel_one.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        json.dumps(
            {
                "API_KEY": "KEY1",
                "CLIENT_CODE": "C1",
                "PIN": "0123",
                "TOTP_KEY": pyotp.random_base32(),
            }
        ),
        encoding="utf-8",
    )
    client = AngelOneQuoteClient(
        project_root=tmp_path,
        allow_sibling_config=False,
        smart_connect_factory=FlakySession,
        rate_limit_sleep=0.0,
        auto_connect=True,
    )
    assert client.is_connected is True
    assert client.auth_token == "Bearer SECRET_OLD_JWT"

    assert client.connect() is False
    assert client.is_connected is False
    assert client.auth_token is None
    assert client.feed_token is None


def test_failed_smartapi_session_and_request_leak_zero_credentials(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_api_key = "TEST_API_KEY_SECRET_XYZ"
    secret_pin = "8642"
    secret_totp = pyotp.random_base32()
    secret_jwt = "eyJhbGciOiJIUzI1NiJ9.SECRET_JWT_PAYLOAD.SIG"

    class LeakyFakeSmartConnect:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key

        def generateSession(
            self, clientCode: str, password: str, totp: str
        ) -> dict[str, Any]:
            # Simulate SmartApi.smartConnect line 246 logging headers + request params via logzero
            logzero.logger.error(
                "Error occurred: Headers={'X-PrivateKey': '%s', 'Authorization': 'Bearer %s'}, "
                "Request={'clientcode': '%s', 'password': '%s', 'totp': '%s'}",
                self.api_key,
                secret_jwt,
                clientCode,
                password,
                totp,
            )
            logging.getLogger("SmartApi.smartConnect").error(
                "Leaky stdlib log api_key=%s pin=%s totp=%s jwt=%s",
                self.api_key,
                password,
                totp,
                secret_jwt,
            )
            return {"status": False, "message": "Invalid TOTP"}

        def getfeedToken(self) -> str:
            return ""

        def ltpData(
            self, exchange: str, tradingsymbol: str, symboltoken: str
        ) -> dict[str, Any]:
            return {"status": False}

        def getMarketData(
            self, mode: str, exchangeTokens: dict[str, list[str]]
        ) -> dict[str, Any]:
            return {"status": False}

        def getCandleData(self, historicDataParams: dict[str, Any]) -> dict[str, Any]:
            return {"status": False}

        def searchScrip(self, exchange: str, searchscrip: str) -> dict[str, Any]:
            return {"status": True, "data": []}

    cfg = tmp_path / "config" / "broker_angel_one.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        json.dumps(
            {
                "API_KEY": secret_api_key,
                "CLIENT_CODE": "C99999",
                "PIN": secret_pin,
                "TOTP_KEY": secret_totp,
            }
        ),
        encoding="utf-8",
    )

    caplog.set_level(logging.DEBUG)
    suppress_broker_loggers()
    client = AngelOneQuoteClient(
        project_root=tmp_path,
        allow_sibling_config=False,
        smart_connect_factory=LeakyFakeSmartConnect,
        auto_connect=True,
    )

    captured = capsys.readouterr()
    combined_output = captured.out + captured.err + caplog.text

    assert client.is_connected is False
    for sensitive in (secret_api_key, secret_pin, secret_totp, secret_jwt):
        assert sensitive not in combined_output


def test_rate_pacer_enforces_035s_minimum_spacing(tmp_path: Path) -> None:
    now = [100.0]
    sleeps: list[float] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    client = AngelOneQuoteClient(
        project_root=tmp_path,
        allow_sibling_config=False,
        auto_connect=False,
        rate_limit_sleep=0.35,
        clock=fake_clock,
        sleeper=fake_sleep,
    )

    client.pace_request()
    now[0] += 0.10
    client.pace_request()
    now[0] += 0.50
    client.pace_request()

    assert len(sleeps) == 1
    assert sleeps[0] == pytest.approx(0.25)


def test_connect_resuppresses_loggers_after_factory_rearm(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    secret_totp = pyotp.random_base32()

    class RearmingFakeSmartConnect:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key
            logzero.logfile(str(tmp_path / "leaky_rearm.log"))
            logging.getLogger("logzero_default").setLevel(logging.DEBUG)

        def generateSession(self, clientCode: str, password: str, totp: str) -> dict[str, Any]:
            logzero.logger.error("leaky bearer=%s pin=%s", "Bearer JWT_LEAK_TOKEN_1234", password)
            return {
                "status": True,
                "data": {"jwtToken": "hdr.pay.sig", "refreshToken": "REF_TOK_999"},
            }

        def getfeedToken(self) -> str:
            return "FEED_TOK_999"

        def ltpData(
            self, exchange: str, tradingsymbol: str, symboltoken: str
        ) -> dict[str, Any]:
            return {"status": False}

        def getMarketData(
            self, mode: str, exchangeTokens: dict[str, list[str]]
        ) -> dict[str, Any]:
            return {"status": False}

        def getCandleData(self, historicDataParams: dict[str, Any]) -> dict[str, Any]:
            return {"status": False}

        def searchScrip(self, exchange: str, searchscrip: str) -> dict[str, Any]:
            return {"status": True, "data": []}

    cfg = tmp_path / "config" / "broker_angel_one.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        json.dumps(
            {
                "API_KEY": "REARM_API_KEY",
                "CLIENT_CODE": "C99",
                "PIN": "4321",
                "TOTP_KEY": secret_totp,
            }
        ),
        encoding="utf-8",
    )
    caplog.set_level(logging.DEBUG)
    client = AngelOneQuoteClient(
        project_root=tmp_path,
        allow_sibling_config=False,
        smart_connect_factory=RearmingFakeSmartConnect,
        auto_connect=True,
    )
    assert client.is_connected is True
    out = capsys.readouterr()
    assert "JWT_LEAK_TOKEN_1234" not in out.out + out.err + caplog.text
    if (tmp_path / "leaky_rearm.log").exists():
        assert "JWT_LEAK_TOKEN_1234" not in (tmp_path / "leaky_rearm.log").read_text(
            encoding="utf-8"
        )


def test_floor_guard_json_secrets_prose_softening_and_gitignore() -> None:
    import importlib.util

    fg_path = Path(__file__).resolve().parents[1] / "scripts" / "floor_guard.py"
    spec = importlib.util.spec_from_file_location("floor_guard_mod", fg_path)
    assert spec is not None and spec.loader is not None
    fg: Any = importlib.util.module_from_spec(spec)
    sys.modules["floor_guard_mod"] = fg
    spec.loader.exec_module(fg)

    # Case-insensitive & JSON-quoted secrets must match SECRET_VALUE_PATTERNS
    for leak in (
        '{"api_key": "SECRET_KEY_VALUE_123"}',
        '{"angel_pin": "0123"}',
        '{"refreshToken": "REFRESH_TOKEN_ABC123"}',
        '{"X-PrivateKey": "PRIVATE_HEADER_KEY"}',
    ):
        assert any(p.search(leak) for p in fg.SECRET_VALUE_PATTERNS), f"Missed: {leak}"

    # Prose softening on numeric rules in CONSTRAINTS.md must be caught
    findings: list[fg.Finding] = []
    fg._check_constraints_diff(
        added=[
            fg.DiffLine(
                "CONSTRAINTS.md",
                10,
                "| **Branch coverage** | `>= 80%` on diff (optional hint only) |",
            )
        ],
        removed=[
            fg.DiffLine(
                "CONSTRAINTS.md",
                10,
                "| **Branch coverage** | `>= 80%` on diff (fail closed) |",
            )
        ],
        findings=findings,
    )
    assert any(f.rule in {"rule-weakened", "threshold-loosened"} for f in findings)

    gitignore = Path(__file__).resolve().parents[1] / ".gitignore"
    gi_lines = {line.strip() for line in gitignore.read_text(encoding="utf-8").splitlines()}
    for required in ("*angel*.json", "*fyers*.json", "*.pem", "*.key", "*.p12"):
        assert required in gi_lines


def test_real_smartconnect_init_offline_neutralizes_app_log_without_ipify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import requests

    from prism_v2.market_data import angel_one as ao_mod

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        requests,
        "get",
        lambda *_args, **_kwargs: type("_StubResp", (), {"text": "127.0.0.1"})(),
    )
    saved_modules = {
        name: mod
        for name, mod in sys.modules.items()
        if name == "SmartApi" or name.startswith("SmartApi.")
    }
    try:
        session = ao_mod._create_smart_connect("REAL_SMARTAPI_SECRET_KEY")
        import logzero

        logzero.logger.error("Should not reach app.log api_key=REAL_SMARTAPI_SECRET_KEY")
        logs_root = tmp_path / "logs"
        if logs_root.exists():
            for log_file in logs_root.rglob("*.log"):
                content = log_file.read_text(encoding="utf-8")
                assert content == ""
                assert "REAL_SMARTAPI_SECRET_KEY" not in content
        assert session is not None
    finally:
        for name in [n for n in sys.modules if n == "SmartApi" or n.startswith("SmartApi.")]:
            sys.modules.pop(name, None)
        sys.modules.update(saved_modules)

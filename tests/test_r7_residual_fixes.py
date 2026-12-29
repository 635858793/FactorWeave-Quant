"""R7 residual fixes: fake success/data must stay dead."""
import asyncio

from core.services.alert_rule_engine import RuleAction, RuleActionType


def test_alert_email_unconfigured_honest_fail(monkeypatch):
    for k in ("FACTOR_SMTP_HOST", "FACTOR_SMTP_USER", "FACTOR_SMTP_FROM"):
        monkeypatch.delenv(k, raising=False)
    act = RuleAction(RuleActionType.EMAIL, "a@example.com")
    assert asyncio.run(act.execute({"rule_name": "t"})) is False


def test_alert_email_real_smtp_path():
    sent = {}

    class FakeSMTP:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self): pass
        def login(self, u, p): sent["login"] = u
        def send_message(self, msg): sent["to"] = msg["To"]

    act = RuleAction(RuleActionType.EMAIL, "a@example.com",
                     parameters={"smtp_host": "smtp.example.com",
                                 "smtp_user": "u@example.com",
                                 "smtp_password": "x",
                                 "smtp_factory": FakeSMTP})
    assert asyncio.run(act.execute({"rule_name": "t"})) is True
    assert sent["to"] == "a@example.com"


def test_industry_unknown_returns_empty_not_fabricated():
    from core.industry_manager import IndustryManager
    mgr = IndustryManager.__new__(IndustryManager)
    mgr.industry_data = {}
    assert mgr.get_industry_stocks("不存在的行业") == []


def test_requirements_specifiers_parse():
    import glob
    from packaging.requirements import Requirement
    bad = []
    for f in glob.glob("requirements*.txt"):
        if "lock" in f:
            continue
        for line in open(f):
            line = line.strip()
            if not line or line.startswith(("#", "-")):
                continue
            try:
                Requirement(line.split(";")[0].strip())
            except Exception as e:
                bad.append((f, line, str(e)))
    assert bad == []

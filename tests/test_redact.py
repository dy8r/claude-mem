from memd.projects import normalise_remote
from memd.redact import Redactor, branch_ticket_prefix


def test_redacts_secrets_emails_ips_and_home():
    r = Redactor({"HC"}, home="/Users/me")
    text = (
        "key sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123 in /Users/me/code/app.py, "
        "mail ivan@example.com, host 10.2.3.4, local 127.0.0.1, "
        "API_KEY=abc123def456ghi789, token: ghp_abcdefghijklmnopqrstuvwxyz0123456789"
    )
    out = r(text)
    assert "sk-ant" not in out and "<secret>" in out
    assert "~/code/app.py" in out and "/Users/me" not in out
    assert "<email>" in out and "ivan@" not in out
    assert "<ip>" in out and "127.0.0.1" in out
    assert "API_KEY=<secret>" in out
    assert "ghp_" not in out


def test_code_that_mentions_tokens_is_left_alone():
    r = Redactor()
    for code in ("max_tokens = 1000", "token_count = compute_tokens(x)", "password_field = form.password"):
        assert r(code) == code


def test_foreign_ticket_keys_redacted_own_tracker_and_standards_kept():
    r = Redactor({"HC"})
    out = r("HC-2142 relates to OPS-77; encoded as UTF-8 with SHA-256 per ISO-8601")
    assert "HC-2142" in out
    assert "OPS-77" not in out and "<ticket>" in out
    assert "UTF-8" in out and "SHA-256" in out and "ISO-8601" in out


def test_no_ticket_redaction_without_known_tracker():
    assert Redactor()("see OPS-77") == "see OPS-77"


def test_branch_ticket_prefix():
    assert branch_ticket_prefix("HC-2142/assistant-resources") == "HC"
    assert branch_ticket_prefix("hc-2727-fix") == "HC"
    assert branch_ticket_prefix("claude/forms-grouping") is None
    assert branch_ticket_prefix(None) is None


def test_normalise_remote():
    assert normalise_remote("git@github.com:Org/Repo.git") == "github.com/org/repo"
    assert normalise_remote("https://github.com/org/repo") == "github.com/org/repo"
    assert normalise_remote("ssh://git@github.com/org/repo.git/") == "github.com/org/repo"

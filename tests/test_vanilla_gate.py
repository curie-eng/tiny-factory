"""Vanilla gate secret-scrubbing tests with a bare Flask context.

HTTP and grant journeys stay in test_gate.py against the real database.
"""


def test_scrub_redacts_secrets_but_keeps_plain_phrases():
    from flask import Flask, g

    from factory.gate import scrub

    plain = "Authorization required."
    bearer_phrase = "Bearer"
    token_phrase = "Bearer required."
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop"
    with Flask(__name__).app_context():
        g.secrets = ["known-secret-value"]
        assert scrub(plain) == plain
        assert scrub(bearer_phrase) == bearer_phrase
        assert scrub(token_phrase) == token_phrase
        assert scrub("os.environ['TF_WORK_DIR']") == "os.environ['TF_WORK_DIR']"
        assert scrub("known-secret-value") == "[redacted]"
        for secret in (
            "Bearer " + "abcdefghijkl",
            "Bearer " + "abc123",
            "tf_" + "abcdef",
            "gh" + "p_" + "abcdef123456",
            "github_" + "pat_" + "abcdef123456",
            "sk-" + "abcdef123456",
            jwt,
        ):
            assert scrub(secret) == "[redacted]"

"""Offline tests for the dashboard probes (no network, no credentials)."""
import importlib.util
import os

HERE = os.path.dirname(__file__)
_spec = importlib.util.spec_from_file_location(
    "dashboard_probes", os.path.join(HERE, "..", "dashboard", "probes.py"))
probes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probes)


def test_short_secret_is_not_replaced_in_published_text(monkeypatch):
    # Replacing a short secret that also occurs in ordinary text reveals it.
    monkeypatch.setenv("KB_PASSWORD", "vfb")
    monkeypatch.delenv("KB_USER", raising=False)
    text = "in repo: src/vfb_connectomics_import/x.tsv"
    assert probes._scrub(text) == text


def test_long_secret_and_basic_token_are_replaced(monkeypatch):
    monkeypatch.setenv("KB_USER", "reader")
    monkeypatch.setenv("KB_PASSWORD", "a-long-enough-password")
    token = probes.kb_auth_header()["Authorization"].split()[1]
    out = probes._scrub("pw a-long-enough-password hdr %s" % token)
    assert "a-long-enough-password" not in out and token not in out

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from setup_deploy import prepare, private_ip

ROOT = Path(__file__).resolve().parents[1]


def deployment_args(folder, **changes):
    return SimpleNamespace(output=folder, vm_ip="192.168.1.20", gpu_ip="192.168.1.30", domain="dungeonbot.example.org",
                           demo=False, vm_port=8443, gpu_port=8443, http_port=80, https_port=443,
                           vm_allowed=None, gpu_allowed=None, **changes)


def test_deployment_secrets_are_separate_private_and_preserved(tmp_path):
    prepare(deployment_args(tmp_path))
    vm = tmp_path / "deploy/vm/.runtime/secrets"
    gpu = tmp_path / "deploy/gpu/.runtime/secrets"
    assert (vm / "service_secret").read_bytes() == (gpu / "service_secret").read_bytes()
    assert (vm / "voice_key").read_bytes() != (gpu / "event_key").read_bytes()
    assert len((vm / "service_secret").read_bytes().strip()) >= 48
    for path in [*vm.iterdir(), *gpu.iterdir()]:
        assert path.stat().st_mode & 0o077 == 0
    cert = x509.load_pem_x509_certificate((vm / "vm.pem").read_bytes())
    ca = x509.load_pem_x509_certificate((vm / "private_ca.pem").read_bytes())
    cert.verify_directly_issued_by(ca)
    assert "vm.internal" in cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
    assert ca.fingerprint(hashes.SHA256()) == x509.load_pem_x509_certificate((gpu / "private_ca.pem").read_bytes()).fingerprint(hashes.SHA256())
    previous = (vm / "voice_key").read_bytes()
    with pytest.raises(ValueError, match="preserve"):
        prepare(deployment_args(tmp_path))
    assert (vm / "voice_key").read_bytes() == previous


@pytest.mark.parametrize("address", ["0.0.0.0", "8.8.8.8", "224.0.0.1", "::"])
def test_private_listener_rejects_public_or_unspecified_bind(address):
    with pytest.raises(ValueError):
        private_ip(address)


def test_container_bootstrap_encodes_database_password_without_printing_it(tmp_path, monkeypatch):
    specification = importlib.util.spec_from_file_location("runtime_entry", ROOT / "deploy/runtime_entry.py")
    runtime = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(runtime)
    file = tmp_path / "password"
    file.write_text("ephemeral:p@ss/with?symbols")
    monkeypatch.setenv("DB_PASSWORD_FILE", str(file))
    monkeypatch.setenv("DATABASE_URL", "before-bootstrap")
    monkeypatch.setenv("DB_HOST", "postgres")
    monkeypatch.setenv("DB_USER", "dungeonbot")
    monkeypatch.setenv("DB_NAME", "dungeonbot")
    runtime.load_secrets()
    import os
    parsed = urlparse(os.environ["DATABASE_URL"])
    from urllib.parse import unquote
    assert unquote(parsed.password) == file.read_text()
    assert parsed.hostname == "postgres"


def test_invalid_peer_cidr_does_not_write_any_key(tmp_path):
    args = deployment_args(tmp_path)
    args.gpu_allowed = "0.0.0.0/0"
    with pytest.raises(ValueError, match="Private"):
        prepare(args)
    assert not list(tmp_path.rglob("*.key"))


def test_health_after_role_never_starts_migrations_or_server(monkeypatch):
    specification = importlib.util.spec_from_file_location("runtime_entry", ROOT / "deploy/runtime_entry.py")
    runtime = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(runtime)
    monkeypatch.setattr(runtime, "load_secrets", lambda: None)
    monkeypatch.setattr(runtime, "healthy", lambda url, private=False: True)
    def prohibited(*args, **kwargs):
        raise AssertionError("Health probe started an application")
    monkeypatch.setattr(runtime.subprocess, "run", prohibited)
    monkeypatch.setattr(runtime.os, "execvp", prohibited)
    for role in ["api", "worker", "voxtral", "llm", "qwen"]:
        args = runtime.arguments([role, "--health"])
        assert runtime.main(args.role, args.health) == 0
    assert runtime.arguments(["exec", "python", "program.py", "--health"]).execution == ["python", "program.py", "--health"]

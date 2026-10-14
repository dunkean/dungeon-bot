#!/usr/bin/env python3
"""Prepare two private deployment bundles; never start Docker or alter local .env."""
import argparse
import ipaddress
import os
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path(__file__).resolve().parents[1]


def private_ip(value):
    address = ipaddress.ip_address(value)
    if address.is_unspecified or address.is_multicast or not address.is_private or address.version != 4:
        raise ValueError("Choose a specific private IPv4 address assigned to the host")
    return str(address)


def private_network(value):
    network = ipaddress.ip_network(value, strict=False)
    if not network.is_private or network.prefixlen == 0:
        raise ValueError("Private peer network required")
    return str(network)


def write_private(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(data.encode() if isinstance(data, str) else data)


def create_pki():
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "DungeonBot private CA")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), critical=True)
            .sign(key, hashes.SHA256()))
    return key, cert


def issue(ca_key, ca_cert, names, address):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])])
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(ca_cert.subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([*(x509.DNSName(name) for name in names), x509.IPAddress(ipaddress.ip_address(address))]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    return key, cert


def key_bytes(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def prepare(args):
    vm_ip, gpu_ip = private_ip(args.vm_ip), private_ip(args.gpu_ip)
    domain = args.domain.lower()
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", domain) or ".." in domain:
        raise ValueError("DNS hostname required, without scheme/port")
    if not args.demo and (domain == "localhost" or "." not in domain):
        raise ValueError("Production requires a public domain")
    if args.demo and domain != "localhost":
        raise ValueError("Container demo uses localhost HTTPS only")
    output = args.output.resolve()
    gpu_allowed = private_network(args.gpu_allowed or gpu_ip + "/32")
    vm_allowed = private_network(args.vm_allowed or vm_ip + "/32")
    vm, gpu = output / "deploy/vm", output / "deploy/gpu"
    for path in (vm / ".env", gpu / ".env", vm / ".runtime", gpu / ".runtime"):
        if path.exists():
            raise ValueError("Deployment bundle exists; preserve its encryption keys and update explicitly")
    ca_key, ca_cert = create_pki()
    write_private(output / "deploy/.runtime-ca/ca.key", key_bytes(ca_key))
    write_private(output / "deploy/.runtime-ca/ca.pem", ca_cert.public_bytes(serialization.Encoding.PEM))
    service_secret = secrets.token_urlsafe(48) + "\n"
    for folder, name, names, address in [(vm, "vm", ["vm.internal", domain], vm_ip), (gpu, "gpu", ["gpu.internal"], gpu_ip)]:
        key, cert = issue(ca_key, ca_cert, names, address)
        destination = folder / ".runtime/secrets"
        write_private(destination / "service_secret", service_secret)
        write_private(destination / "private_ca.pem", ca_cert.public_bytes(serialization.Encoding.PEM))
        write_private(destination / (name + ".key"), key_bytes(key))
        write_private(destination / (name + ".pem"), cert.public_bytes(serialization.Encoding.PEM))
        (folder / ".runtime/state").mkdir(mode=0o700)
        for directory in ("caddy-data", "caddy-config"):
            (folder / ".runtime/state" / directory).mkdir(mode=0o700)
    write_private(vm / ".runtime/secrets/db_password", secrets.token_urlsafe(32))
    write_private(vm / ".runtime/secrets/voice_key", Fernet.generate_key())
    write_private(gpu / ".runtime/secrets/event_key", Fernet.generate_key())
    for name in ("models", "model-cache"):
        (gpu / ".runtime" / name).mkdir(mode=0o700)
    common = f"VM_PRIVATE_IP={vm_ip}\nVM_PRIVATE_PORT={args.vm_port}\nGPU_PRIVATE_IP={gpu_ip}\nGPU_PRIVATE_PORT={args.gpu_port}\nAPP_UID={os.getuid()}\nAPP_GID={os.getgid()}\n"
    vm_env = f"PUBLIC_DOMAIN={domain}\nPUBLIC_BIND_IP={'127.0.0.1' if args.demo else '0.0.0.0'}\nPUBLIC_HTTP_PORT={args.http_port}\nPUBLIC_HTTPS_PORT={args.https_port}\nGPU_ALLOWED_CIDR={gpu_allowed}\n"
    gpu_env = f"VM_ALLOWED_CIDR={vm_allowed}\n"
    if args.demo:
        gpu_env += "COMPOSE_PROFILES=\n"
    else:
        gpu_env += "COMPOSE_PROFILES=voxtral,llm\nASR_BACKEND=voxtral_realtime\nASR_MODEL=mistralai/Voxtral-Mini-4B-Realtime-2602\nASR_GPU=1\nDIAR_GPU=0\nLLM_GPU=0\nASR_MEMORY_FRACTION=0.45\nLLM_MEMORY_FRACTION=0.24\nLLM_PROVIDER=local\nLLM_MODEL=Qwen/Qwen2.5-1.5B-Instruct\n"
    write_private(vm / ".env", common + vm_env)
    write_private(gpu / ".env", common + gpu_env)
    print("VM/GPU bundles prepared; secrets were not printed. Keep the CA key offline.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vm-ip", required=True)
    parser.add_argument("--gpu-ip", required=True)
    parser.add_argument("--domain", required=True)
    parser.add_argument("--output", type=Path, default=ROOT)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--vm-port", type=int, default=8443)
    parser.add_argument("--gpu-port", type=int, default=8443)
    parser.add_argument("--http-port", type=int, default=80)
    parser.add_argument("--https-port", type=int, default=443)
    parser.add_argument("--vm-allowed")
    parser.add_argument("--gpu-allowed")
    args = parser.parse_args()
    if not all(1 <= port <= 65535 for port in (args.vm_port, args.gpu_port, args.http_port, args.https_port)):
        parser.error("Ports must be between 1 and 65535")
    try:
        prepare(args)
    except ValueError as error:
        parser.exit(1, str(error) + "\n")

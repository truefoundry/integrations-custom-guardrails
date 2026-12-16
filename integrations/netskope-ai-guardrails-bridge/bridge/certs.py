"""Self-signed certificate for the bridge's own HTTPS endpoint.

Generate it once and mount the same files into every replica, so the gateway's
``ca_cert`` matches whichever replica answers. Skip this when a load balancer
in front holds a publicly trusted certificate.
"""

from __future__ import annotations

import datetime
import ipaddress
import os

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

DEFAULT_VALIDITY_DAYS = 825


def generate_self_signed(
    hostnames: list[str], ips: list[str], days: int = DEFAULT_VALIDITY_DAYS
) -> tuple[bytes, bytes]:
    """Returns ``(cert_pem, key_pem)`` for a certificate valid for every hostname and IP given."""
    if not hostnames and not ips:
        raise ValueError("give at least one --hostname or --ip")
    key = ec.generate_private_key(ec.SECP256R1())
    common_name = hostnames[0] if hostnames else ips[0]
    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, common_name),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Netskope AI Guardrails bridge"),
        ]
    )
    names: list[x509.GeneralName] = [x509.DNSName(h) for h in hostnames]
    names += [x509.IPAddress(ipaddress.ip_address(ip)) for ip in ips]
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=True,
                crl_sign=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return cert.public_bytes(serialization.Encoding.PEM), key_pem


def write_pair(out_dir: str, cert_pem: bytes, key_pem: bytes) -> tuple[str, str]:
    """Writes ``tls.crt`` (0644) and ``tls.key`` (0600). Refuses to overwrite either."""
    os.makedirs(out_dir, exist_ok=True)
    cert_path, key_path = os.path.join(out_dir, "tls.crt"), os.path.join(out_dir, "tls.key")
    for path in (cert_path, key_path):
        if os.path.exists(path):
            raise FileExistsError(f"{path} already exists")
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(key_pem)
    with open(cert_path, "wb") as handle:
        handle.write(cert_pem)
    os.chmod(cert_path, 0o644)
    return cert_path, key_path

"""TLS configuration builder supporting ephemeral in-memory certs, PEM files, or TCP."""

from __future__ import annotations

import datetime
import ipaddress
import logging
import os
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from OpenSSL import crypto
from twisted.internet import ssl

from archive_of_our_inbox.config import TLSConfig

logger = logging.getLogger(__name__)


def _write_public_cert_atomic(path: Path, cert_pem: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}"
    with open(tmp_path, "wb") as handle:
        handle.write(cert_pem)
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, path)


def _generate_ephemeral_pem() -> tuple[bytes, bytes]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.datetime.now(datetime.timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.DNSName("archive-of-our-inbox"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    return cert_pem, key_pem


def build_tls_options(config: TLSConfig) -> ssl.CertificateOptions | None:
    """Return Twisted ``CertificateOptions`` for IMAPS, or ``None`` for plaintext TCP."""
    if (config.cert_path is None) != (config.key_path is None):
        raise ValueError(
            "IMAP_TLS_CERT and IMAP_TLS_KEY must either both be set or both be empty"
        )

    if not config.enabled:
        logger.info("IMAP TLS disabled; serving plaintext TCP")
        return None

    if config.cert_path is not None and config.key_path is not None:
        cert_bytes = config.cert_path.read_bytes()
        key_bytes = config.key_path.read_bytes()
        priv = ssl.PrivateCertificate.loadPEM(cert_bytes + b"\n" + key_bytes)
        logger.info(
            "Loaded IMAP TLS certificate=%s key=%s",
            config.cert_path,
            config.key_path,
        )
        return ssl.CertificateOptions(
            privateKey=priv.privateKey.original,
            certificate=priv.original,
            raiseMinimumTo=ssl.TLSVersion.TLSv1_2,
        )

    cert_pem, key_pem = _generate_ephemeral_pem()
    logger.info("Generated ephemeral in-memory RSA-2048 TLS certificate")
    if config.cert_out_path is not None:
        _write_public_cert_atomic(config.cert_out_path, cert_pem)
        logger.info("Wrote ephemeral TLS certificate to %s", config.cert_out_path)

    pkey = crypto.load_privatekey(crypto.FILETYPE_PEM, key_pem)
    x509_obj = crypto.load_certificate(crypto.FILETYPE_PEM, cert_pem)
    return ssl.CertificateOptions(
        privateKey=pkey,
        certificate=x509_obj,
        raiseMinimumTo=ssl.TLSVersion.TLSv1_2,
    )

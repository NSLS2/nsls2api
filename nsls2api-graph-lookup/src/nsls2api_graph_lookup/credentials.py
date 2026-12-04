"""Load the app's private key and certificate, and check that they belong together."""

import base64
import binascii
import re
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization

_KEY_BLOCK = re.compile(
    rb"-----BEGIN ((?:RSA |EC )?PRIVATE KEY)-----.+?-----END \1-----", re.DOTALL
)


class CredentialError(Exception):
    """The key or certificate is missing or unusable. The message never holds key material."""


@dataclass(frozen=True)
class Credentials:
    private_key_pem: str
    thumbprint: str


def _read(path: Path, what: str) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise CredentialError(f"cannot read the {what} {path}: {exc.strerror}") from exc


def _load_certificate(path: Path) -> x509.Certificate:
    data = _read(path, "certificate")
    try:
        if b"-----BEGIN CERTIFICATE-----" in data:
            return x509.load_pem_x509_certificate(data)
        return x509.load_der_x509_certificate(base64.b64decode(data, validate=False))
    except (ValueError, binascii.Error) as exc:
        raise CredentialError(f"{path} is not a certificate") from exc


def load_credentials(key_file: Path, certificate_file: Path) -> Credentials:
    """The key file may also hold the certificate; only its private key block is used."""
    match = _KEY_BLOCK.search(_read(key_file, "private key"))
    if match is None:
        raise CredentialError(f"{key_file} holds no unencrypted PEM private key")
    key_pem = match.group(0)
    try:
        key = serialization.load_pem_private_key(key_pem, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
        raise CredentialError(f"{key_file} is not a usable private key") from exc

    certificate = _load_certificate(certificate_file)
    spki = serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    if certificate.public_key().public_bytes(*spki) != key.public_key().public_bytes(
        *spki
    ):
        raise CredentialError(
            f"{certificate_file} does not match {key_file}: rotate them together"
        )

    # Entra identifies a registered certificate by its SHA-1 thumbprint. It names the
    # certificate; it does not protect anything.
    thumbprint = certificate.fingerprint(hashes.SHA1()).hex().upper()
    return Credentials(private_key_pem=key_pem.decode("ascii"), thumbprint=thumbprint)

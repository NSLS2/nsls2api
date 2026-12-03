import base64

import pytest
from cryptography.hazmat.primitives import hashes, serialization

from nsls2api_graph_lookup.credentials import CredentialError, load_credentials
from tests.conftest import make_key_and_certificate


def test_loads_the_key_and_the_thumbprint(key_and_certificate):
    key_file, certificate_file, certificate = key_and_certificate
    credentials = load_credentials(key_file, certificate_file)
    assert credentials.private_key_pem.startswith("-----BEGIN PRIVATE KEY-----")
    assert (
        credentials.thumbprint == certificate.fingerprint(hashes.SHA1()).hex().upper()
    )


def test_the_key_file_may_also_hold_the_certificate(key_and_certificate, tmp_path):
    key_file, certificate_file, certificate = key_and_certificate
    combined = tmp_path / "both.pem"
    combined.write_bytes(
        key_file.read_bytes() + certificate.public_bytes(serialization.Encoding.PEM)
    )
    credentials = load_credentials(combined, certificate_file)
    assert "CERTIFICATE" not in credentials.private_key_pem


def test_accepts_a_pem_certificate(key_and_certificate, tmp_path):
    key_file, _, certificate = key_and_certificate
    pem = tmp_path / "cert.pem"
    pem.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    assert load_credentials(key_file, pem).thumbprint


def test_a_certificate_for_another_key_is_refused(key_and_certificate, tmp_path):
    key_file, _, _ = key_and_certificate
    _, other = make_key_and_certificate("other")
    other_file = tmp_path / "other.cer"
    other_file.write_bytes(
        base64.b64encode(other.public_bytes(serialization.Encoding.DER))
    )
    with pytest.raises(CredentialError, match="does not match"):
        load_credentials(key_file, other_file)


def test_a_missing_file_is_named_without_its_content(key_and_certificate, tmp_path):
    _, certificate_file, _ = key_and_certificate
    with pytest.raises(CredentialError, match="cannot read the private key"):
        load_credentials(tmp_path / "missing.pem", certificate_file)


def test_a_file_without_a_key_is_refused(key_and_certificate, tmp_path):
    _, certificate_file, _ = key_and_certificate
    bad = tmp_path / "bad.pem"
    bad.write_text("not a key")
    with pytest.raises(CredentialError, match="no unencrypted PEM private key"):
        load_credentials(bad, certificate_file)


def test_a_file_that_is_not_a_certificate_is_refused(key_and_certificate, tmp_path):
    key_file, _, _ = key_and_certificate
    bad = tmp_path / "bad.cer"
    bad.write_text("garbage")
    with pytest.raises(CredentialError, match="is not a certificate"):
        load_credentials(key_file, bad)

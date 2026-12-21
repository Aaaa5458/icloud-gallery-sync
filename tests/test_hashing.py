from igsync.hashing import (
    fingerprint_is_specific_hash,
    fingerprint_matches,
    fingerprint_variants,
    hash_bytes,
    normalize_fingerprint,
)


def test_hash_and_fingerprint_variants():
    hashes = hash_bytes(b"hello")
    assert hashes.sha256 == "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    variants = fingerprint_variants(hashes)
    assert hashes.sha256 in variants
    assert hashes.sha256.upper() in variants
    assert fingerprint_matches(hashes, hashes.sha256)
    assert fingerprint_matches(hashes, f"sha256:{hashes.sha256.upper()}")
    assert fingerprint_matches(hashes, "opaque-value") is False
    assert normalize_fingerprint(' "SHA256:abc" ') == "abc"


def test_fingerprint_is_specific_hash():
    assert fingerprint_is_specific_hash("a" * 32)
    assert fingerprint_is_specific_hash("A" * 40)
    assert fingerprint_is_specific_hash("sha256:" + "b" * 64)
    assert fingerprint_is_specific_hash("opaque-value") is False
    assert fingerprint_is_specific_hash(None) is False
    assert fingerprint_is_specific_hash("AdNhb3BhcXVlZmluZ2VycHJpbnQ=") is False


def test_file_hash(tmp_path):
    path = tmp_path / "x.bin"
    path.write_bytes(b"abc" * 1000)
    assert hash_bytes(path.read_bytes()).sha256 == __import__("hashlib").sha256(
        path.read_bytes()
    ).hexdigest()

"""DKIM signing for tests: keys made with openssl at test time, never stored."""

import base64
import functools
import subprocess

import dkim

SELECTOR = b"k1"


@functools.cache
def keypair(label: str = "sender") -> tuple[bytes, bytes]:
    """(private PEM, DNS TXT record). A label gives a separate key, e.g. a forger's."""
    private = subprocess.run(
        ["openssl", "genrsa", "2048"], capture_output=True, check=True
    ).stdout
    public = subprocess.run(
        ["openssl", "rsa", "-pubout", "-outform", "DER"],
        input=private,
        capture_output=True,
        check=True,
    ).stdout
    return private, b"v=DKIM1; k=rsa; p=" + base64.b64encode(public)


def sign(raw: bytes, domain: str, label: str = "sender", length: bool = False) -> bytes:
    """Prefix raw with a DKIM-Signature for domain, made with label's key."""
    private, _ = keypair(label)
    header = dkim.sign(
        raw,
        SELECTOR,
        domain.encode(),
        private,
        include_headers=[b"from", b"to", b"subject", b"message-id"],
        length=length,
    )
    return header + raw


def dns_for(*domains: str):
    """A TXT lookup that publishes the 'sender' key for each domain, and nothing else."""
    _, record = keypair("sender")
    names = {f"{SELECTOR.decode()}._domainkey.{d}.".encode() for d in domains}

    def lookup(name, timeout=5):
        return record if name in names else None

    return lookup

"""Human-readable distribution codes and their on-chain hash.

Members type these by hand, so the alphabet drops characters that look alike
(0/O, 1/I/L) and the code is grouped for legibility: `UAIF-A3K9-XWPQ`.
"""

import secrets

from eth_utils.crypto import keccak

PREFIX = "UAIF"
GROUPS = 2
GROUP_SIZE = 4
# Crockford-style alphabet: no 0, O, 1, I, L, U.
ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"


def generate_plain_code() -> str:
    """A fresh code. ~30^8 ≈ 6.6e11 combinations, so collisions are unlikely;
    the unique constraint on `plain_code` is the real guard."""
    groups = ["".join(secrets.choice(ALPHABET) for _ in range(GROUP_SIZE)) for _ in range(GROUPS)]
    return "-".join([PREFIX, *groups])


def hash_code(plain_code: str) -> str:
    """`keccak256(abi.encodePacked(plainCode))`, as the contract computes it
    when verifying a redemption. Returns a 0x-prefixed hex string."""
    return "0x" + keccak(text=plain_code).hex()

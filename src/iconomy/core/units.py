"""Token unit conversion, in one place.

UAIFAIToken is a standard 18-decimal ERC20: the chain counts wei-like integers
while members think in whole UAIFAI. Mixing the two is how you end up showing
someone a balance of 420000000000000000000.
"""

TOKEN_DECIMALS = 18
WEI_PER_TOKEN = 10**TOKEN_DECIMALS


def to_tokens(amount_wei: int) -> int:
    """Chain units → whole UAIFAI, truncating the fraction."""
    # int() first: SQLAlchemy hands Numeric columns back as Decimal.
    whole: int = int(amount_wei) // WEI_PER_TOKEN
    return whole


def to_wei(amount_tokens: int) -> int:
    """Whole UAIFAI → chain units."""
    chain_units: int = int(amount_tokens) * WEI_PER_TOKEN
    return chain_units

import secrets


def generate_otp(length: int = 6) -> int:
    """Returns a random code with exactly `length` digits, from a secure source."""
    lowest = 10 ** (length - 1)
    return lowest + secrets.randbelow(9 * lowest)

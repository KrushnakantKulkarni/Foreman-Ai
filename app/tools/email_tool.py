async def send_email(
    to: str,
    subject: str,
    body: str,
) -> dict:
    """Simulate email delivery without contacting an external service."""
    return {
        "status": "mocked",
        "to": to,
        "subject": subject,
    }

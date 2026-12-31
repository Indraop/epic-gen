"""Fmail disposable mailbox integration (https://fmail.bd/developers)."""

from .fmail_client import (
    DEFAULT_BASE_URL,
    FmailError,
    check_health,
    check_promo_link_once,
    create_mailbox,
    extract_otp_from_message,
    extract_promo_link_from_message,
    get_message_by_id,
    list_messages,
    wait_for_otp_code,
    wait_for_promo_link,
)

__all__ = [
    "DEFAULT_BASE_URL",
    "FmailError",
    "check_health",
    "check_promo_link_once",
    "create_mailbox",
    "extract_otp_from_message",
    "extract_promo_link_from_message",
    "get_message_by_id",
    "list_messages",
    "wait_for_otp_code",
    "wait_for_promo_link",
]

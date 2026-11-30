from unittest.mock import MagicMock, patch

from app.services import email


def test_unconfigured_sos_email_does_not_log_personal_details(caplog, capsys):
    with patch.object(email, "SMTP_HOST", ""):
        delivered = email.send_sos_alert(
            ship_email="ship@example.com", crew_name="Sensitive Crew Name",
            crew_email="crew@example.com", vessel="Sensitive Vessel",
            port_name="Sensitive Port", lat=17.72, lng=83.31,
        )
    assert delivered is False
    output = caplog.text + capsys.readouterr().out
    for value in ("Sensitive", "crew@example.com", "ship@example.com", "17.72", "83.31"):
        assert value not in output


def test_smtp_failure_does_not_log_provider_exception_contents(caplog):
    with patch.object(email, "SMTP_HOST", "fixture"), patch.object(
        email.smtplib, "SMTP", side_effect=RuntimeError("Sensitive 17.72 crew@example.com")
    ):
        assert not email.send_email("crew@example.com", "Sensitive", "17.72")
    assert "Sensitive" not in caplog.text
    assert "17.72" not in caplog.text
    assert "crew@example.com" not in caplog.text


def test_configured_smtp_still_receives_the_message():
    smtp = MagicMock()
    smtp.send_message.return_value = {}
    with patch.object(email, "SMTP_HOST", "fixture"), patch.object(
        email.smtplib, "SMTP"
    ) as connect:
        connect.return_value.__enter__.return_value = smtp
        assert email.send_email("crew@example.com", "Subject", "Body")
    message = smtp.send_message.call_args.args[0]
    assert message["To"] == "crew@example.com"
    assert "Body" in message.get_content()


def test_partial_smtp_refusal_is_not_reported_as_success(caplog):
    smtp = MagicMock()
    smtp.send_message.return_value = {"ship@example.com": (550, b"Sensitive provider detail")}
    with patch.object(email, "SMTP_HOST", "fixture"), patch.object(email.smtplib, "SMTP") as connect:
        connect.return_value.__enter__.return_value = smtp
        assert not email.send_sos_alert(
            ship_email="ship@example.com", crew_name="Crew", crew_email="crew@example.com",
            vessel="Vessel", port_name="Port", lat=None, lng=None,
        )
    assert "ship@example.com" not in caplog.text
    assert "Sensitive provider detail" not in caplog.text

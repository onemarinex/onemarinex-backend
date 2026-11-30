from unittest.mock import MagicMock, patch

from app.services import whatsapp


def test_provider_failure_body_is_not_logged(caplog):
    response = MagicMock(status_code=400, text="Sensitive GPS 17.72 crew@example.test")
    with patch.object(whatsapp.httpx, "post", return_value=response):
        assert not whatsapp._post_template_message("1234567890", "sos_message_to_crew_in_danger", [])
    assert "status=400" in caplog.text
    assert "Sensitive" not in caplog.text
    assert "crew@example.test" not in caplog.text


def test_provider_exception_contents_are_not_logged(caplog):
    with patch.object(whatsapp.httpx, "post", side_effect=RuntimeError("Sensitive GPS 17.72 crew@example.test")):
        assert not whatsapp._post_template_message("1234567890", "sos_message_to_crew_in_danger", [])
    assert "RuntimeError" in caplog.text
    assert "Sensitive" not in caplog.text
    assert "crew@example.test" not in caplog.text

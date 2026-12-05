"""Smoke test: package is importable."""


def test_import_p_mail_client():
    import p_mail_client

    assert p_mail_client is not None

"""A package failure names its exception type, message and raising frame."""

import os

from jarvis_cd.core.package_errors import log_package_failure, package_error_text


def _raise_from_package():
    filename = os.path.join(os.sep, "site", "demo", "demo", "hello", "pkg.py")
    code = compile("\n\ndef start(config):\n    return config['nprocs']\n", filename, "exec")
    scope: dict = {}
    exec(code, scope)
    try:
        scope["start"]({})
    except KeyError as exc:
        return exc, filename
    raise AssertionError("no KeyError")


def test_error_text_names_type_message_and_package_frame(capsys):
    exc, filename = _raise_from_package()
    assert package_error_text(exc, "demo.hello") == (
        f"KeyError: 'nprocs' (at {filename}:4 in start)"
    )
    text = log_package_failure("starting", {"pkg_id": "hello", "pkg_type": "demo.hello"}, exc)
    out = capsys.readouterr().out
    assert f"Error starting package hello: {text}" in out
    assert "Traceback (most recent call last)" in out

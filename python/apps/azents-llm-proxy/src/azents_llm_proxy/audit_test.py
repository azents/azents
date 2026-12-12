"""Installed core inventory, not a mocked feature/license-gate assertion."""

import importlib.util

from azents_llm_proxy.audit import verify_core_composition


def test_installed_proxy_core_has_audited_pin_and_notice_without_enterprise() -> None:
    composition = verify_core_composition()
    assert composition.version == "1.112.5"
    assert composition.file_count > 0
    assert composition.license_files
    assert importlib.util.find_spec("meteorjson") is not None
    assert importlib.util.find_spec("orjson") is None

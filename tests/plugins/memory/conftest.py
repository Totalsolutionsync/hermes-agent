"""The Kynver plugin's context diet patches core globals when the provider registers; undo it after each
test so a test that loads the provider cannot change the behaviour other tests pin."""

import pytest


@pytest.fixture(autouse=True)
def _undo_kynver_context_diet():
    yield
    try:
        from plugins.memory.kynver.context_diet import remove_context_diet
    except Exception:
        return
    remove_context_diet()

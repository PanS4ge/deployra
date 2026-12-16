from types import SimpleNamespace

from deployra_backend import enroll


class State(dict):
    paired = False

    def update(self, **values):
        super().update(values)


def ctx(code="", **state):
    return SimpleNamespace(config=SimpleNamespace(pair_code=code, pair_file=""), state=State(state))


def test_code_from_panel_command_replaces_generated_one():
    c = ctx(" dplr-aaaa-bbbb-cccc ", pairing_code="DPLR-OLD1-OLD2-OLD3")
    assert enroll.ensure_pairing_code(c) == "DPLR-AAAA-BBBB-CCCC" == c.state["pairing_code"]


def test_without_code_generated_one_stays_the_same():
    c = ctx()
    code = enroll.ensure_pairing_code(c)
    assert code.startswith("DPLR-") and enroll.ensure_pairing_code(c) == code

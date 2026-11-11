import pytest

from blackpdf.core.history import History


def test_undo_redo_cycle():
    history = History()
    history.push("rotar", b"v1")
    assert history.can_undo() and not history.can_redo()
    assert history.undo_label() == "rotar"
    assert history.undo(b"v2") == b"v1"
    assert history.can_redo()
    assert history.redo_label() == "rotar"
    assert history.redo(b"v1") == b"v2"
    assert history.can_undo()


def test_push_clears_redo():
    history = History()
    history.push("a", b"1")
    history.undo(b"2")
    history.push("b", b"3")
    assert not history.can_redo()


def test_limit_is_respected():
    history = History(limit=30)
    for i in range(40):
        history.push(str(i), bytes([i]))
    assert len(history) == 30
    restored = []
    current = b"now"
    while history.can_undo():
        current = history.undo(current)
        restored.append(current)
    assert restored[-1] == bytes([10])


def test_invalid_limit():
    with pytest.raises(ValueError):
        History(limit=0)


def test_clear():
    history = History()
    history.push("a", b"1")
    history.clear()
    assert not history.can_undo() and not history.can_redo()


def test_position_tells_when_the_saved_state_is_back():
    history = History(limit=5)
    assert history.position == 0
    history.push("a", b"0")
    history.push("b", b"1")
    assert history.position == 2
    history.undo(b"2")
    history.undo(b"1")
    assert history.position == 0, "deshecho todo: el mismo estado que al principio"
    history.redo(b"0")
    assert history.position == 1


def test_memory_budget_forgets_the_oldest_steps_but_keeps_the_last_one():
    history = History(limit=30, max_bytes=1000)
    for index in range(5):
        history.push(str(index), bytes(400))
    assert len(history) == 2 and history.size <= 1000, "solo caben dos copias de 400 bytes"
    assert history.undo_label() == "4"
    huge = History(max_bytes=100)
    huge.push("enorme", bytes(500))
    assert huge.can_undo(), "el último paso se puede deshacer aunque él solo pase del tope"

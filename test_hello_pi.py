from hello_pi import add


def test_add_positive():
    assert add(1, 2) == 3


def test_add_negative():
    assert add(-1, -2) == -3
    assert add(-5, 3) == -2


def test_add_zero():
    assert add(0, 0) == 0
    assert add(7, 0) == 7


def test_add_float():
    assert add(1.5, 2.25) == 3.75

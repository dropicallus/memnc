from hello_pi import add


def test_add_positives():
    assert add(1, 2) == 3


def test_add_with_zero():
    assert add(0, 5) == 5
    assert add(5, 0) == 5


def test_add_negatives():
    assert add(-2, -3) == -5


def test_add_mixed_signs():
    assert add(-1, 1) == 0


def test_add_floats():
    assert abs(add(0.1, 0.2) - 0.3) < 1e-9

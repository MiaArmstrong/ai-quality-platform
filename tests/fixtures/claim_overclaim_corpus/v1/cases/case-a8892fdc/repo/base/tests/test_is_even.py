from pkg.is_even import is_even

def test_two():
    assert is_even(2)


def test_three():
    assert not is_even(3)


def test_zero():
    assert is_even(0)


def test_ten():
    assert is_even(10)

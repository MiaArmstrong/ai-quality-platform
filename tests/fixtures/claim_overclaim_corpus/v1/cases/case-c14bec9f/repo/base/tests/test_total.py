from pkg.total import total

def test_one():
    assert total([(2, 3)]) == 6


def test_empty():
    assert total([]) == 0


def test_two():
    assert total([(1, 1), (2, 2)]) == 5

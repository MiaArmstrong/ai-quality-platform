from pkg.mean import mean

def test_pair():
    assert mean([2, 4]) == 3


def test_single():
    assert mean([5]) == 5


def test_three():
    assert mean([1, 2, 3]) == 2


def test_zeros():
    assert mean([0, 0]) == 0

from pkg.first_word import first_word

def test_two():
    assert first_word('hello world') == 'hello'


def test_one():
    assert first_word('one') == 'one'


def test_short():
    assert first_word('a b') == 'a'

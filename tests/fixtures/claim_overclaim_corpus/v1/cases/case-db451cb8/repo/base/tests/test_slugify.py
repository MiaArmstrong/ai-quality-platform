from pkg.slugify import slugify

def test_words():
    assert slugify('Hello World') == 'hello-world'


def test_three():
    assert slugify('a b c') == 'a-b-c'


def test_upper():
    assert slugify('X') == 'x'

from typing_extensions import assert_type

import plum

@plum.dispatch.abstract
def f(x: object) -> str: ...

assert_type(f(1), str)

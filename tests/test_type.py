import abc
import enum
import sys
import typing
from numbers import Number
from typing import Annotated, Any, Literal, Union

import pytest

from plum._type import (
    ModuleType,
    PromisedType,
    ResolvableType,
    TypeHintWrapper,
    _is_hint,
    _literal_key,
    _literals,
    _OpaqueHint,
    _substitute_any,
    _type_hint_eq,
    _type_hint_le,
    _wrap_type_hint,
    cache_key,
    is_cacheable,
    is_faithful,
    resolve_type_hint,
    type_mapping,
)
from plum._util import Callable

skip_if_less_than_py310 = pytest.mark.skipif(
    sys.version_info < (3, 10),
    reason="Requires Python 3.10 or higher.",
)


def test_resolvabletype():
    t = ResolvableType("int")
    assert t.__name__ == "int"
    assert t.resolve() is t
    assert t.deliver(int) is t
    assert t.resolve() is int


def test_promisedtype():
    t = PromisedType("int")
    assert t.__name__ == "PromisedType[int]"
    assert t.resolve() is t
    assert t.deliver(int) is t
    assert t.resolve() is int


def test_promsedtype_default_name():
    t = PromisedType()
    assert t.__name__ == "PromisedType[SomeType]"


@pytest.mark.parametrize(
    "module, name, type",
    [
        ("typing", "Union", typing.Union),
        ("__builtin__", "int", int),
        ("__builtins__", "int", int),
        ("builtins", "int", int),
    ],
)
def test_moduletype(module, name, type):
    t = ModuleType(module, name)
    assert t.__name__ == f"ModuleType[{module}.{name}]"
    assert t.resolve() is t
    assert t.retrieve()
    assert t.resolve() is type

    t = ModuleType("<nonexistent>", "f")
    assert not t.retrieve()


def test_moduletype_allow_fail():
    t_not_allowed = ModuleType("__builtin__", "nonexisting")
    t_allowed = ModuleType("__builtin__", "nonexisting", allow_fail=True)

    with pytest.raises(AttributeError):
        t_not_allowed.retrieve()

    assert not t_allowed.retrieve()


def test_moduletype_condition():
    store = {"condition": False}
    t = ModuleType("builtins", "int", condition=lambda: store["condition"])
    assert not t.retrieve()
    store["condition"] = True
    assert t.retrieve()


def test_moduletype_faithful(monkeypatch):
    class Module:
        class A:
            __faithful__ = False

        class B:
            pass

        class C:
            pass

    module = Module()
    monkeypatch.setitem(sys.modules, "mymodule", module)

    # Test retrieving a type with `__faithful__` already set.

    t = ModuleType("mymodule", "A", faithful=False)
    assert t.retrieve()
    assert t.retrieve()  # Doing it twice is OK.
    assert t.resolve() is module.A
    assert not t.resolve().__faithful__

    t = ModuleType("mymodule", "A", faithful=True)
    with pytest.raises(TypeError, match="`A.__faithful__` is already set"):
        t.retrieve()

    # Test retrieving a type and setting `__faithful__` to `False`.
    t = ModuleType("mymodule", "B", faithful=False)
    assert t.retrieve()
    assert t.retrieve()  # Doing it twice is OK.
    assert t.resolve() is module.B
    assert not t.resolve().__faithful__

    # Test retrieving a type and setting `__faithful__` to `True`.
    t = ModuleType("mymodule", "C", faithful=True)
    assert t.retrieve()
    assert t.retrieve()  # Doing it twice is OK.
    assert t.resolve() is module.C
    assert t.resolve().__faithful__


def test_is_hint():
    assert not _is_hint(int)
    assert _is_hint(typing.Union[int, float])  # noqa: UP007
    assert _is_hint(int | float)
    assert _is_hint(Callable)
    assert _is_hint(type[int])
    assert _is_hint(Annotated[Number, "units"])


def test_is_hint_class_declared_with_exec():
    """Test that a class declared with `exec` is not a hint.

    Such a class has `__module__ == "builtins"`, like `list[int]`.
    """
    ns = {}
    exec("import typing\nclass Proto(typing.Protocol):\n    def foo(self): ...\n", ns)
    assert ns["Proto"].__module__ == "builtins"
    assert not _is_hint(ns["Proto"])
    assert not is_faithful(ns["Proto"])
    # Subscripted built-ins are still hints.
    assert _is_hint(list[int])
    assert _is_hint(type[int])
    assert not _is_hint(list)


@skip_if_less_than_py310
def test_is_hint_new_union():
    assert int | float


def test_type_mapping():
    assert resolve_type_hint(int) is int
    try:
        type_mapping[int] = float
        assert resolve_type_hint(int) is float
    finally:
        del type_mapping[int]


@pytest.mark.parametrize(
    "pseudo_int",
    [
        PromisedType("int").deliver(int),
        # We deliver a promised type to a promised type, which means that the
        # resolution must resolve deliveries.
        PromisedType("int").deliver(PromisedType("int").deliver(int)),
        ModuleType("builtins", "int"),
    ],
)
def test_resolve_type_hint(pseudo_int):
    # Test leaves.
    assert resolve_type_hint(None) is None
    assert resolve_type_hint(Ellipsis) is Ellipsis
    assert resolve_type_hint(int) is int
    assert resolve_type_hint(typing.Any) is typing.Any
    assert resolve_type_hint(Callable) is Callable

    # Test composition.
    assert resolve_type_hint((pseudo_int, pseudo_int)) == (int, int)
    assert resolve_type_hint([pseudo_int, pseudo_int]) == [int, int]

    def _combo0(fake, real):
        return fake | float, real | float

    def _combo1(fake, real):
        return typing.Union[fake, float], typing.Union[real, float]  # noqa: UP007

    def _combo2(fake, real):
        return Callable[[fake, float], fake], Callable[[real, float], real]

    def _combo3(fake, real):
        return _combo2(*_combo1(fake, real))

    def _combo4(fake, real):
        return _combo3(*_combo2(*_combo1(fake, real)))

    for combo in [_combo0, _combo1, _combo2, _combo3, _combo4]:
        fake, real = combo(pseudo_int, int)
        assert resolve_type_hint(fake) == real

    class A:
        pass

    # Test warning.
    a = A()
    with pytest.warns(Warning, match=r"(?i)could not resolve the type hint"):
        assert resolve_type_hint(a) is a


def test_resolve_type_hint_moduletype_recursion():
    t = ModuleType("<nonexistent>", "f")
    assert resolve_type_hint(t) == t


@skip_if_less_than_py310
def test_resolve_type_hint_new_union():
    assert resolve_type_hint(float | int) == float | int


def test_resolve_type_hint_annotated(recwarn):
    # The metadata must be left alone, even when it looks like a resolvable type.
    metadata = ModuleType("builtins", "float")
    hint = Annotated[ModuleType("builtins", "int"), "units", metadata]
    assert resolve_type_hint(hint) == Annotated[int, "units", metadata]
    assert len(recwarn) == 0


def test_is_faithful():
    # Example of a not faithful type.
    t_nf = Callable[[int], int]

    # Test leaves.
    assert is_faithful(typing.Any)
    assert is_faithful(Callable)
    assert is_faithful(None)
    assert is_faithful(Ellipsis)

    # Test composition.
    # Lists:
    assert is_faithful([int, float])
    assert not is_faithful([int, t_nf])
    # Tuples:
    assert is_faithful((int, float))
    assert not is_faithful((int, t_nf))
    # `Callable`:
    assert not is_faithful(Callable[[int], int])
    # `Union`:
    assert is_faithful(typing.Union[int, float])  # noqa: UP007
    assert not is_faithful(typing.Union[int, t_nf])  # noqa: UP007
    assert is_faithful(int | float)  # noqa: UP007
    assert not is_faithful(int | t_nf)
    # `tuple[()]` matches only the empty tuple:
    assert not is_faithful(tuple[()])
    assert not is_faithful(typing.Tuple[()])  # noqa: UP006
    assert is_faithful(tuple)
    assert is_faithful(typing.Tuple)  # noqa: UP006

    # Test warning.
    with pytest.warns(
        Warning, match=r"(?i)could not determine whether `(.*)` is faithful or not"
    ):
        assert not is_faithful(1)


def test_is_faithful_does_not_call_eq():
    """Test that `is_faithful` does not call `__eq__` on the hint."""

    class NoEq:
        def __eq__(self, other):
            raise AssertionError("`__eq__` must not be called.")

    with pytest.warns(Warning, match="(?i)could not determine"):
        assert not is_faithful(NoEq())


def test_is_faithful_custom_metaclass():
    class A:
        pass

    class BMeta(type):
        def __instancecheck__(self, cls):
            pass

    class B(metaclass=BMeta):
        pass

    assert is_faithful(A)
    assert not is_faithful(B)


def test_is_faithful_abcmeta():
    class A(metaclass=abc.ABCMeta):  # noqa: B024
        pass

    assert is_faithful(A)


def test_is_faithful_dunder():
    """Check that `__faithful__` works."""

    class UnfaithfulClass:
        __faithful__ = False

    class FaithfulClass:
        __faithful__ = True

    assert not is_faithful(UnfaithfulClass)
    assert is_faithful(FaithfulClass)


@skip_if_less_than_py310
def test_is_faithful_new_union():
    assert is_faithful(int | float)


def test_is_faithful_literal(recwarn):
    assert not is_faithful(Literal[1])
    # There should be no warnings.
    assert len(recwarn) == 0


def test_type_hint_eq():
    """Regression test for https://github.com/beartype/plum/issues/295.

    `Any` must compare equal only to `Any`, never to an unrelated concrete type.
    """
    assert _type_hint_eq(Any, Any)
    assert not _type_hint_eq(Any, int)
    assert not _type_hint_eq(int, Any)
    assert not _type_hint_eq(Any, object)
    assert not _type_hint_eq(object, Any)

    assert _type_hint_eq(int, int)
    assert not _type_hint_eq(int, float)

    # Equivalent but not identical types should still compare equal.
    assert _type_hint_eq(Union[int, bool], int)  # noqa: UP007


def test_type_hint_le():
    """Regression test for https://github.com/beartype/plum/issues/295.

    `Any` must stay the unique least-specific type - a subhint of nothing but
    itself, even though everything else remains a subhint of it.
    """
    assert _type_hint_le(Any, Any)
    assert not _type_hint_le(Any, int)
    assert not _type_hint_le(Any, object)

    # Ordinary subhint relationships still work as before.
    assert _type_hint_le(int, Any)
    assert _type_hint_le(int, int)
    assert _type_hint_le(int, Number)
    assert not _type_hint_le(Number, int)


def test_type_hint_eq_nested_any():
    """`Any` nested inside a parameterised hint must not collide either.

    The rewrite in `_substitute_any` has to reach every level, not just the root.
    """
    assert not _type_hint_eq(list[Any], list[int])
    assert not _type_hint_eq(dict[str, Any], dict[str, int])
    assert not _type_hint_eq(list[list[Any]], list[list[int]])
    assert not _type_hint_eq(tuple[int, Any], tuple[int, str])

    # `Any` inside a `Union` must not collapse the `Union` onto a concrete type.
    assert not _type_hint_eq(int, int | Any)

    # A nested `Any` stays the least specific argument, as at the root.
    assert _type_hint_le(list[int], list[Any])
    assert not _type_hint_le(list[Any], list[int])

    # Identical nestings still compare equal, and unrelated ones still do not.
    assert _type_hint_eq(list[Any], list[Any])
    assert _type_hint_eq(list[int], list[int])
    assert not _type_hint_eq(list[Any], dict[str, Any])


def test_substitute_any_rebuilds_hints():
    """Every hint form plum may hold must survive the rewrite unchanged in shape."""
    # `Literal`'s arguments are values, not hints, so they must be left alone.
    assert _substitute_any(Literal["a", "b"]) == Literal["a", "b"]
    # Hints without an `Any` come back untouched.
    assert _substitute_any(list[int]) == list[int]
    assert _substitute_any(int) is int

    assert _substitute_any(Any) is object
    assert _substitute_any(list[Any]) == list[object]
    assert _substitute_any(dict[str, Any]) == dict[str, object]
    assert _substitute_any(tuple[Any, ...]) == tuple[object, ...]
    assert _substitute_any(list[list[Any]]) == list[list[object]]
    assert _substitute_any(Union[int, Any]) == Union[int, object]  # noqa: UP007
    assert _substitute_any(int | Any) == int | object
    # `Callable` stores its parameters in a list.
    assert _substitute_any(Callable[[int, Any], Any]) == Callable[[int, object], object]
    assert _substitute_any(Callable[..., Any]) == Callable[..., object]


def test_wrap_type_hint_unhashable_hint():
    """An unhashable hint cannot be cached but must still be wrapped."""
    hint = Annotated[list[Any], {"a": 1}]
    assert _wrap_type_hint(hint) == TypeHintWrapper(Annotated[list[object], {"a": 1}])
    # A hashable one is cached, which is the point of the helper.
    assert _wrap_type_hint(list[Any]) is _wrap_type_hint(list[Any])


def test_wrap_type_hint_unwrappable_hint():
    """Regression test for https://github.com/beartype/plum/discussions/298.

    A hint that `beartype.door.TypeHint` refuses to parse at all - such as a Sphinx
    `autodoc_mock_imports` placeholder, which fakes just enough of a class to be used
    as an annotation - must not raise. It is wrapped as opaque instead, comparing
    equal only to an opaque wrapper around an equal hint.
    """
    hint_a = object()
    hint_b = object()

    with pytest.warns(Warning, match=r"(?i)could not wrap the type hint"):
        assert _wrap_type_hint(hint_a) == _OpaqueHint(hint_a)
    assert _wrap_type_hint(hint_a) != _OpaqueHint(hint_b)
    assert _type_hint_le(hint_a, hint_a)

    # Comparisons against an ordinary, wrappable hint must not raise either,
    # regardless of which side is unwrappable.
    assert not _type_hint_eq(hint_a, int)
    assert not _type_hint_le(hint_a, int)
    assert not _type_hint_le(int, hint_a)


class _Unfaithful:
    __faithful__ = False


@pytest.mark.parametrize(
    "hint, faithful, cacheable",
    [
        (int, True, True),
        (typing.Tuple, True, True),  # noqa: UP006
        (type[int], False, True),
        (typing.Type[int], False, True),  # noqa: UP006
        (typing.Union[type[int], str], False, True),  # noqa: UP007
        ((type[int], int), False, True),
        (tuple[()], False, False),
        (typing.Union[tuple[()], int], False, False),  # noqa: UP007
        (typing.Literal[1], False, True),
        (typing.Union[typing.Literal[1], type[int]], False, True),  # noqa: UP007
        (list[typing.Literal[1]], False, False),
        (list[type[int]], False, False),
        (type[_Unfaithful], False, False),
        (type[list[int]], False, False),
    ],
)
def test_is_faithful_is_cacheable(hint, faithful, cacheable):
    """Test `is_faithful` and `is_cacheable` on hints where the two can differ."""
    assert is_faithful(hint) is faithful
    assert is_cacheable(hint) is cacheable


def test_cache_key():
    """Test that `cache_key` tells apart values of different types and classes."""
    assert cache_key(1) == cache_key(2)
    assert cache_key(1) != cache_key("x")
    assert cache_key(True) != cache_key(1)
    assert cache_key(int) == cache_key(int)
    assert cache_key(int) != cache_key(str)


def test_cache_key_metaclass_eq():
    """Test `cache_key` for classes whose metaclass overrides `__eq__`."""

    class MetaUnhashable(type):
        def __eq__(cls, other):
            return cls is other

    class Unhashable(metaclass=MetaUnhashable):
        pass

    assert hash(cache_key(Unhashable)) == hash(cache_key(Unhashable))
    assert cache_key(Unhashable) == cache_key(Unhashable)

    class MetaAlwaysEqual(type):
        def __eq__(cls, other):
            return True

        __hash__ = type.__hash__

    class A(metaclass=MetaAlwaysEqual):
        pass

    class B(metaclass=MetaAlwaysEqual):
        pass

    assert cache_key(A) != cache_key(B)


def test_type_hint_eq_generic_origin(dispatch):
    """Regression test for https://github.com/beartype/beartype/issues/745.

    Generic aliases with equal arguments but different origins must differ.
    """
    T = typing.TypeVar("T")

    class Base(typing.Generic[T]):
        pass

    class Sub(Base[T]):
        pass

    class Unrelated(typing.Generic[T]):
        pass

    assert not _type_hint_eq(Base[int], Sub[int])
    assert not _type_hint_eq(Base[int], Unrelated[int])
    assert not _type_hint_eq(list[Base[int]], list[Sub[int]])
    assert _type_hint_eq(Base[int], Base[int])

    @dispatch
    def f(x: Base[int]):
        return "base"

    @dispatch
    def f(x: Sub[int]):
        return "sub"

    assert len(f.methods) == 2
    assert f(Base[int]()) == "base"
    assert f(Sub[int]()) == "sub"


def test_cache_key_literals():
    """Test that `cache_key` keys a value by itself only if `literals` names it."""
    literals = frozenset({1, "a"})
    assert cache_key(1, literals) != cache_key(2, literals)
    assert cache_key(2, literals) == cache_key(3, literals)
    assert cache_key("a", literals) != cache_key("b", literals)
    # `True == 1`, so `True in literals`, but the type keeps them apart.
    assert cache_key(True, literals) != cache_key(1, literals)
    # Values that can match no `Literal` share a key, even if they are unhashable.
    assert cache_key(1.5, literals) == cache_key(2.5, literals)
    assert cache_key([1], literals) == cache_key([2], literals)
    assert hash(cache_key([1], literals)) == hash(cache_key([2], literals))
    # Without literals, values are not captured.
    assert cache_key(1) == cache_key(2)


def test_cache_key_literals_subclass():
    """Test that an instance of a subclass is keyed by identity."""
    literals = frozenset({1, "a"})

    class MyInt(int):
        pass

    class Unhashable(str):
        __hash__ = None  # type: ignore[assignment]

    one = MyInt(1)
    assert cache_key(one, literals) == cache_key(one, literals)
    assert cache_key(one, literals) != cache_key(MyInt(1), literals)
    a = Unhashable("a")
    assert hash(cache_key(a, literals)) == hash(cache_key(a, literals))

    class MyEnum(enum.IntEnum):
        A = 1
        B = 2

    assert cache_key(MyEnum.A, literals) != cache_key(MyEnum.B, literals)


def test_literals():
    """Test that `_literals` collects the values of nested `Literal`s."""
    assert _literals(int) == frozenset()
    assert _literals(Literal[1, "a"]) == {1, "a"}
    assert _literals(Union[Literal[1], Literal[2], int]) == {1, 2}  # noqa: UP007
    assert _literals((Literal[1], Literal[True])) == {1}


def test_literal_key_agrees_with_cache_key():
    """Test that `_literal_key` gives the same keys as `cache_key`."""
    literals = frozenset({1, "a", None})

    class MyInt(int):
        pass

    class Color(enum.Enum):
        RED = 1

    class Meta(type):
        pass

    class WithMeta(metaclass=Meta):
        pass

    key = _literal_key(literals)
    one = MyInt(1)
    for x in [1, 2, True, False, "a", "b", b"a", None, 1.5, [1], int, WithMeta, one]:
        assert key(x) == cache_key(x, literals), x
    assert key(Color.RED) == cache_key(Color.RED, literals)

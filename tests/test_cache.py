import itertools
import random
import sys
import threading
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Literal

import pytest

import plum
from .util import benchmark
from plum import _function as _function_module
from plum._function import _LITERAL_CACHE_LIMIT, Function
from plum._resolver import _MAX_ORDERED_METHODS


def _traced():
    """Whether a tracer is attached, which inflates a cache hit far more than a miss.

    See #315 for the numbers.
    """
    # `sys.gettrace` sees any trace function, including coverage's up to Python 3.13.
    # From 3.14, coverage uses `sys.monitoring` by default and installs no trace
    # function, so ask `coverage` itself as well.
    if sys.gettrace() is not None:
        return True
    try:
        import coverage
    except ImportError:  # pragma: no cover
        return False
    return coverage.Coverage.current() is not None


def assert_cache_performance(f, f_native):
    if _traced():
        pytest.skip("A tracer is attached, which skews the hit/miss timing.")

    # Time the performance of a native call.
    dur_native = benchmark(f_native, (1,), n=250, burn=10)

    def resolve_registrations():
        for f in plum.Function._instances:
            f._resolve_pending_registrations()

    def setup_no_cache():
        plum.clear_all_cache()
        resolve_registrations()

    # Time the performance of a cache miss.
    dur_first = benchmark(f, (1,), n=250, burn=10, setup=setup_no_cache)

    # Time the performance of a cache hit.
    plum.clear_all_cache()
    resolve_registrations()
    dur = benchmark(f, (1,), n=250, burn=10)

    # A cached call should not be more than 50 times slower than a native call.
    assert dur <= 50 * dur_native

    # A first call should not be more than 2000 times slower than a cached call.
    assert dur_first <= 2000 * dur

    # The cached call should be at least 4 times faster than a first call.
    assert dur <= dur_first / 4


@pytest.mark.benchmark
def test_cache_function(dispatch: plum.Dispatcher):
    def f_native(x):
        pass

    @dispatch
    def f(x):
        pass

    @dispatch
    def f(x: int | float):
        pass

    @dispatch
    def f(x: int | float | str):
        pass

    assert_cache_performance(f, f_native)


# This class needs to be in the global scope, otherwise it cannot its methods cannot
# obtains a reference to it.


class A:
    _dispatch = plum.Dispatcher()

    @_dispatch
    def __call__(self, x: int):
        pass

    @_dispatch
    def __call__(self, x: str):
        pass

    @_dispatch
    def go(self, x: int):
        pass

    @_dispatch
    def go(self, x: str):
        pass

    @_dispatch
    def go_again(self, x: int):
        pass

    @_dispatch
    def go_again(self, x: str):
        pass


@pytest.mark.benchmark
def test_cache_class():
    class ANative:
        def __call__(self, x):
            pass

        def go(self, x):
            pass

        def go_again(self, x):
            pass

    a_native = ANative()
    a = A()

    # Test performance of calls.
    assert_cache_performance(a, a_native)

    # Test performance of method calls.
    assert_cache_performance(lambda x: a.go(x), lambda x: a_native.go(x))

    # Test performance of static calls.
    assert_cache_performance(
        lambda x: A.go_again(a, x),
        lambda x: ANative.go_again(a_native, x),
    )


def test_cache_clearing(dispatch: plum.Dispatcher):
    @dispatch
    def f(x: int):
        return 1

    @dispatch
    def f(x: float):
        return 2

    assert len(f._cache) == 0
    assert len(f._resolver) == 0

    assert f(1) == 1
    # Check that cache is used.
    assert len(f._cache) == 1
    assert len(f._resolver) == 2

    # Clear via the dispatcher.
    dispatch.clear_cache()
    assert len(f._cache) == 0
    assert len(f._resolver) == 0

    # Run the function again.
    assert f(1) == 1
    assert len(f._cache) == 1
    assert len(f._resolver) == 2

    # Clear via `clear_all_cache`.
    plum.clear_all_cache()
    assert len(f._cache) == 0
    assert len(f._resolver) == 0

    # Run the function one last time.
    assert f(1) == 1
    assert len(f._cache) == 1
    assert len(f._resolver) == 2


def test_cache_unfaithful(dispatch: plum.Dispatcher):
    @dispatch
    def f(x: int):
        return 1

    @dispatch
    def f(x: list[int]):
        return 2

    # `f` is not cacheable, but for `1` the method on `list[int]` is ruled out, so the
    # method for `int` is cached. For `[1]`, it is not.
    assert f(1) == 1
    assert f([1]) == 2
    assert list(f._cache) == [(int,)]


def test_cache_empty_tuple(dispatch: plum.Dispatcher):
    """Test that `tuple[()]` is not cached on `type(x)` alone."""

    @dispatch
    def f(x: tuple[()]):
        return "empty"

    @dispatch
    def f(x: tuple):
        return "tuple"

    assert f(()) == "empty"
    assert f((1,)) == "tuple"


def test_cache_protocol_declared_with_exec(dispatch: plum.Dispatcher):
    """Test that a `Protocol` declared with `exec` is not cached on `type(x)` alone.

    Whether `x` matches a runtime-checkable `Protocol` can depend on attributes of the
    instance, so it is not faithful wherever the class was declared.
    """
    ns = {}
    exec(
        "import typing\n"
        "@typing.runtime_checkable\n"
        "class HasFoo(typing.Protocol):\n"
        "    def foo(self): ...\n",
        ns,
    )
    has_foo = ns["HasFoo"]

    @dispatch
    def f(x: has_foo):
        return "foo"

    @dispatch
    def f(x: object):
        return "object"

    class A:
        pass

    with_foo, without_foo = A(), A()
    with_foo.foo = lambda: 1
    assert f(with_foo) == "foo"
    assert f(without_foo) == "object"


def test_cache_type_x(dispatch: plum.Dispatcher):
    """Test that dispatch on `type[t]` is cached per class, also when added later."""

    @dispatch
    def f(x: object):
        return "object"

    assert f(int) == "object"
    assert f(str) == "object"
    # `f` is faithful, so both calls share the entry for `type`.
    assert set(f._cache) == {(type,)}

    @dispatch
    def f(x: type[int]):
        return "type[int]"

    assert f(int) == "type[int]"
    assert f(bool) == "type[int]"
    assert f(str) == "object"
    assert f(1) == "object"
    # One entry per class and one for `int` instances. The entry for `type` is gone.
    assert len(f._cache) == 4
    assert (type,) not in f._cache


def test_cache_type_x_and_int(dispatch: plum.Dispatcher):
    """Test caching of `type[t]` next to a faithful argument."""

    @dispatch
    def f(x: type[int], n: int):
        return "int"

    @dispatch
    def f(x: type[str], n: int):
        return "str"

    assert f(int, 1) == "int"
    assert f(str, 1) == "str"
    assert f(int, 2) == "int"
    assert len(f._cache) == 2


def test_cache_type_x_metaclass(dispatch: plum.Dispatcher):
    """Test dispatch on classes whose metaclass makes them equal or unhashable."""

    class MetaAlwaysEqual(type):
        def __eq__(cls, other):
            return True

        __hash__ = type.__hash__

    class A(metaclass=MetaAlwaysEqual):
        pass

    class B(metaclass=MetaAlwaysEqual):
        pass

    class MetaUnhashable(type):
        __hash__ = None

    class C(metaclass=MetaUnhashable):
        pass

    @dispatch
    def f(x: type[A]):
        return "A"

    @dispatch
    def f(x: object):
        return "object"

    assert f(A) == "A"
    assert f(B) == "object"
    assert f(C) == "object"
    assert f(A) == "A"


def test_invoke_type_x(dispatch: plum.Dispatcher):
    """Test that `invoke` works for a function that dispatches on `type[t]`."""

    @dispatch
    def f(x: type[int]):
        return "type[int]"

    @dispatch
    def f(x: object):
        return "object"

    assert f.invoke(type[int])(int) == "type[int]"
    assert f.invoke(object)(int) == "object"
    assert f(int) == "type[int]"


def test_cache_literal(dispatch: plum.Dispatcher):
    """Test that a function dispatching on `Literal` caches one entry per value."""

    @dispatch
    def f(x: Literal[1]):
        return "one"

    @dispatch
    def f(x: Literal[2]):
        return "two"

    @dispatch
    def f(x: int):
        return "int"

    f._resolve_pending_registrations()
    assert f._resolver.is_cacheable and not f._resolver.is_faithful
    assert len(f._cache) == 0

    assert f(1) == "one"
    assert f(2) == "two"
    assert f(3) == "int"
    # Distinct literal values must not collide: one entry each.
    assert len(f._cache) == 3
    # And the cached answers must still be the right ones.
    assert (f(1), f(2), f(3)) == ("one", "two", "int")
    assert len(f._cache) == 3


def test_cache_literal_bool_and_int(dispatch: plum.Dispatcher):
    """Test that `True` and `1`, which are equal, are cached separately."""

    @dispatch
    def f(x: Literal[True]):
        return "true"

    @dispatch
    def f(x: int):
        return "int"

    assert f(True) == "true"
    assert f(1) == "int"
    assert f(0) == "int"
    # `True == 1`, so only their types keep these entries apart.
    assert len(f._cache) == 3


def test_cache_literal_unhashable_argument(dispatch: plum.Dispatcher):
    """Test that an unhashable argument does not make the cache key raise."""

    @dispatch
    def f(x: Literal[1]):
        return "one"

    @dispatch
    def f(x: object):
        return "object"

    assert f([1, 2]) == "object"
    assert f(1) == "one"


def test_cache_literal_and_type_x(dispatch: plum.Dispatcher):
    """Test caching of a function that dispatches on both `Literal` and `type[t]`."""

    @dispatch
    def f(x: Literal[1]):
        return "one"

    @dispatch
    def f(x: type[int]):
        return "type[int]"

    @dispatch
    def f(x: object):
        return "object"

    assert f(1) == "one"
    assert f(int) == "type[int]"
    assert f(2) == "object"
    assert f(str) == "object"
    assert len(f._cache) == 4


def test_cache_literal_subclass_eq(dispatch: plum.Dispatcher):
    """Test that a subclass with a non-transitive `__eq__` is dispatched correctly."""

    class W(int):
        def __hash__(self):
            return 0

        def __eq__(self, other):
            if type(other) is W:
                return True
            return int.__eq__(self, other)

    @dispatch
    def f(x: Literal[1]):
        return "one"

    @dispatch
    def f(x: int):
        return "int"

    assert f(W(1)) == "one"
    assert f(W(2)) == "int"
    # And in the other warm-up order.
    f.clear_cache()
    assert f(W(2)) == "int"
    assert f(W(1)) == "one"


def test_cache_literal_subclass(dispatch: plum.Dispatcher):
    """Test dispatch and per-object caching of an instance of a subclass."""

    class MyInt(int):
        pass

    @dispatch
    def f(x: Literal[1]):
        return "one"

    @dispatch
    def f(x: int):
        return "int"

    assert f(MyInt(1)) == "one"
    assert f(MyInt(2)) == "int"
    assert f(MyInt(1)) == "one"
    assert len(f._cache) == 3


def test_cache_literal_and_int(dispatch: plum.Dispatcher):
    """Test that values no `Literal` names share one entry, in every argument."""

    @dispatch
    def f(x: Literal["a", "b"], n: int):
        return "literal"

    @dispatch
    def f(x: str, n: int):
        return "str"

    for i in range(100):
        assert f("a", i) == "literal"
        assert f("c", i) == "str"
    assert len(f._cache) == 2


def test_cache_literal_limit(dispatch: plum.Dispatcher):
    """Test that the cache of a function dispatching on `Literal` is limited.

    An instance of a subclass of `str` is keyed by identity, so it would otherwise add
    an entry for every call.
    """

    class Tag(str):
        pass

    @dispatch
    def f(x: Literal["ready"]):
        return "ready"

    @dispatch
    def f(x: str):
        return "other"

    for i in range(_LITERAL_CACHE_LIMIT + 100):
        assert f(Tag(f"v{i}")) == "other"

    n = len(f._cache)
    assert n < _LITERAL_CACHE_LIMIT
    # Values that are first seen after the cache filled up are still cached.
    assert f(Tag("ready")) == "ready"
    assert f("ready") == "ready"
    assert len(f._cache) == n + 2


def test_might_match_cache_rules_out_methods(dispatch):
    """Test that the might-match cache holds only the methods that are not ruled out,
    and that the method is cached if they are all cacheable."""

    @dispatch
    def f(x: list[int]):
        return "list[int]"

    @dispatch
    def f(x: list[str]):
        return "list[str]"

    @dispatch
    def f(x: int):
        return "int"

    assert f([1]) == "list[int]"
    assert f(["a"]) == "list[str]"
    assert f(1) == "int"

    # A `list` cannot match `int`, so the methods on lists are left for it.
    assert list(f._might_match_cache) == [(list,)]
    entries, _ = f._might_match_cache[(list,)]
    assert len(entries) == 2
    # An `int` can only match the method on `int`, which is cacheable, so that method
    # is cached.
    assert list(f._cache) == [(int,)]


def test_might_match_cache_literal_and_type(dispatch):
    """Test that methods on `Literal` and `type[...]` are ruled out by value and by
    class."""

    @dispatch
    def f(x: Literal[1]):
        return "1"

    @dispatch
    def f(x: type[int]):
        return "type[int]"

    @dispatch
    def f(x: list[int]):
        return "list[int]"

    @dispatch
    def f(x: object):
        return "object"

    assert f(1) == "1"
    assert f(2) == "object"
    assert f(int) == "type[int]"
    assert f(str) == "object"
    assert f([1]) == "list[int]"
    # Only a `list` can match the method on `list[int]`, so all others are cached.
    assert len(f._cache) == 4
    assert len(f._might_match_cache) == 1


def test_might_match_cache_clearing(dispatch: plum.Dispatcher):
    """Test that registering a method and clearing the cache clear the might-match
    cache."""

    @dispatch
    def f(x: list[int]):
        return "list[int]"

    assert f([1]) == "list[int]"

    @dispatch
    def f(x: list[str]):
        return "list[str]"

    # The new method must be considered for `list` arguments.
    assert f(["a"]) == "list[str]"

    dispatch.clear_cache()
    assert not f._might_match_cache
    assert f([1]) == "list[int]"
    plum.clear_all_cache()
    assert not f._might_match_cache


# A compiled `Function` does not allow its methods to be replaced on an instance.
@pytest.mark.incompatible_with_mypyc
def test_might_match_cache_sees_a_pending_registration(dispatch):
    """Test that a registration made pending after the might-match cache is read is
    still considered."""

    @dispatch
    def f(x: list[int]):
        return "list[int]"

    @dispatch
    def f(x: list[str]):
        return "list[str]"

    assert f([1]) == "list[int]"
    original = f._resolve_pending_registrations

    def register_then_flush():
        # Runs after the bucket for `list` is read and before resolution.
        f.register(lambda x: "list[float]", plum.Signature(list[float]))
        del f._resolve_pending_registrations
        original()

    f._resolve_pending_registrations = register_then_flush
    assert f([1.0]) == "list[float]"


def test_might_match_cache_preserves_ambiguity_and_precedence(dispatch):
    """Test that narrowing preserves ambiguity and its resolution by precedence."""

    @dispatch
    def f(x: list[int], y: object):
        return 1

    @dispatch
    def f(x: object, y: list[int]):
        return 2

    @dispatch(precedence=1)
    def g(x: list[int], y: object):
        return 1

    @dispatch
    def g(x: object, y: list[int]):
        return 2

    with pytest.raises(plum.AmbiguousLookupError):
        f([1], [1])
    assert g([1], [1]) == 1


def test_might_match_cache_preserves_not_found(dispatch):
    """Test that a lookup error lists all methods, not only the narrowed ones."""

    @dispatch
    def f(x: list[int]):
        return 1

    @dispatch
    def f(x: tuple[int, ...]):
        return 2

    with pytest.raises(plum.NotFoundLookupError) as e:
        f(["a"])
    assert len(e.value.methods) == 2


def test_might_match_cache_handles_varargs_and_arities(dispatch):
    """Test that narrowing respects arities and varargs."""

    @dispatch
    def f(x: int, *xs: list[int]):
        return "varargs"

    @dispatch
    def f(x: int):
        return "one"

    @dispatch
    def f(x: int, y: int):
        return "two"

    assert f(1) == "one"
    assert f(1, 2) == "two"
    assert f(1, [1]) == "varargs"
    assert f(1, [1], [2]) == "varargs"


class _PropertyLiar:
    """Claims to be a `list` through a `__class__` property if `pretend`."""

    def __init__(self, pretend):
        self.pretend = pretend

    @property
    def __class__(self):  # noqa: PLW3201
        return list if self.pretend else _PropertyLiar

    def __len__(self):
        return 1

    def __getitem__(self, i):
        return 1


class _GetattributeLiar:
    """Claims to be a `list` through `__getattribute__` if `pretend`."""

    def __init__(self, pretend):
        self.pretend = pretend

    def __getattribute__(self, name):
        if name == "__class__" and object.__getattribute__(self, "pretend"):
            return list
        return object.__getattribute__(self, name)

    def __len__(self):
        return 1

    def __getitem__(self, i):
        return 1


@pytest.mark.parametrize("liar", [_PropertyLiar, _GetattributeLiar])
@pytest.mark.parametrize("hint", [list, list[int]])
def test_might_match_cache_class_liars(dispatch, liar, hint):
    """Test that a value whose `__class__` is not its type is resolved over all
    methods."""

    @dispatch
    def f(x: hint):
        return "list"

    @dispatch
    def f(x: dict[str, int]):  # Makes `f` uncacheable.
        return "dict"

    @dispatch
    def f(x: object):
        return "object"

    # Same type, but only one claims to be a `list`.
    assert f(liar(True)) == "list"
    assert f(liar(False)) == "object"
    # For the second value, the method on `object` is cached under the type, so a
    # value that claims to be a `list` now gets it too. A function whose methods are
    # all cacheable works in the same way.
    assert f(liar(True)) == "object"


def test_might_match_cache_weakref_proxies(dispatch):
    """Test that a weak proxy is resolved over all methods.

    All proxies have the same type, but `isinstance` sees the class of the referent.
    """
    import weakref

    class A:
        pass

    class B:
        pass

    @dispatch
    def f(x: A):
        return "A"

    @dispatch
    def f(x: B):
        return "B"

    @dispatch
    def f(x: list[int]):  # Makes `f` uncacheable.
        return "list[int]"

    a, b = A(), B()
    pa, pb = weakref.proxy(a), weakref.proxy(b)
    assert (f(pa), f(pb), f(pa), f(pb)) == ("A", "B", "A", "B")


def test_might_match_cache_is_bounded(dispatch):
    """Test that the might-match cache is emptied when it is full."""
    from plum._function import _MIGHT_MATCH_CACHE_LIMIT

    @dispatch
    def f(x: list[int]):
        return "list[int]"

    @dispatch
    def f(x: object):
        return "object"

    # The method on `list[int]` is left for every subclass of `list`, so each one adds
    # an entry.
    n = _MIGHT_MATCH_CACHE_LIMIT + 50
    for i in range(n):
        assert f(type(f"L{i}", (list,), {})(["a"])) == "object"
    assert len(f._might_match_cache) == n - _MIGHT_MATCH_CACHE_LIMIT
    assert f([1]) == "list[int]"


def test_might_match_cache_is_not_allocated_for_cacheable_functions(dispatch):
    """Test that a cacheable function does not allocate a might-match cache."""

    @dispatch
    def f(x: int):
        return "int"

    assert f(1) == "int"
    assert f._might_match_cache is None


@pytest.mark.incompatible_with_mypyc
def test_might_match_bucket_overtaken_by_a_clear_is_not_cached(monkeypatch, dispatch):
    """Test that a bucket built before a `clear_cache` is not stored after it."""

    @dispatch
    def f(x: list[int]):
        return "v1"

    f._resolve_pending_registrations()

    building, invalidated, parked_once = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    original = _function_module.resolution_order

    def parked(methods):
        # Park after narrowing and before the store. Only the first call parks.
        out = original(methods)
        if not parked_once.is_set():
            parked_once.set()
            building.set()
            assert invalidated.wait(5), "the clear never landed"
        return out

    monkeypatch.setattr(_function_module, "resolution_order", parked)
    with ThreadPoolExecutor(1) as pool:
        # `[1]` and `["a"]` below share a runtime type (`list`), so both key the
        # might-match cache under the same bucket, `(list,)`.
        call = pool.submit(f, [1])
        assert building.wait(5), "the parked thread never reached the park"

        @dispatch
        def f(x: list[str]):  # noqa: F811
            return "v2"

        f._resolve_pending_registrations()
        assert not f._might_match_cache  # Cleared by the registration.

        # Warm a *new* `(list,)` bucket, correctly narrowed to both methods now
        # that the registration has landed.
        assert f(["a"]) == "v2"
        assert len(f._might_match_cache[(list,)][0]) == 2

        invalidated.set()
        call.result(5)

    # The parked build, narrowed to only the superseded `list[int]` method, must
    # not have overwritten the freshly warmed two-method bucket.
    assert len(f._might_match_cache[(list,)][0]) == 2
    assert f(["a"]) == "v2"


_mro_dispatch = plum.Dispatcher()


class _MroBase:
    def f(self, x):
        return "base"


class _MroSub(_MroBase):
    @_mro_dispatch
    def f(self, x: list[int]):
        return "sub"


def test_might_match_cache_orders_a_comparable_bucket(dispatch):
    """Test that a bucket of comparable methods is in resolution order."""

    @dispatch
    def f(x: list):
        return "list"

    @dispatch
    def f(x: list[int]):
        return "list[int]"

    assert f([1]) == "list[int]"
    assert f(["a"]) == "list"
    entries, first_wins = f._might_match_cache[(list,)]
    assert first_wins
    assert [impl(None) for _, impl, _ in entries] == ["list[int]", "list"]


def test_might_match_cache_settles_an_unordered_bucket_on_a_unique_match(dispatch):
    """Test that an unordered bucket settles a call that matches one method."""

    @dispatch
    def f(x: list[int]):
        return "list[int]"

    @dispatch
    def f(x: list[str]):
        return "list[str]"

    assert f([1]) == "list[int]"
    assert f(["a"]) == "list[str]"
    # The empty list matches both, so the bucket cannot be ordered.
    assert not f._might_match_cache[(list,)][1]
    # Several matches or none fall through to full resolution.
    with pytest.raises(plum.AmbiguousLookupError):
        f([])
    with pytest.raises(plum.NotFoundLookupError):
        f([1.0])


@pytest.mark.incompatible_with_mypyc
def test_might_match_cache_fallback_resolves_against_the_current_methods(
    monkeypatch, dispatch
):
    """Test that a call the bucket does not settle resolves over the current methods."""

    @dispatch
    def f(x: list[int]):
        return "list[int]"

    @dispatch
    def f(x: list[str]):
        return "list[str]"

    # Warm an incomparable, two-method bucket for `list` arguments.
    assert f([1]) == "list[int]"
    assert f(["a"]) == "list[str]"
    assert not f._might_match_cache[(list,)][1]

    reached_fallback, registered = threading.Event(), threading.Event()
    original, target = Function.resolve_method, f

    def parked(self, *args, **kw_args):
        if self is target:
            reached_fallback.set()
            # Park until the registration below is pending.
            assert registered.wait(5), "the registration never landed"
        return original(self, *args, **kw_args)

    monkeypatch.setattr(Function, "resolve_method", parked)
    with ThreadPoolExecutor(1) as pool:
        # A list of floats matches neither registered method: falls through to
        # the fallback, past both fast paths.
        call = pool.submit(f, [1.0])
        assert reached_fallback.wait(5), "the parked thread never reached the fallback"

        @dispatch
        def f(x: list[float]):  # noqa: F811
            return "list[float]"

        f._resolve_pending_registrations()
        registered.set()

        assert call.result(5) == "list[float]"


def test_might_match_cache_orders_equally_specific_methods_by_registration(dispatch):
    """Test that an ordered bucket breaks a tie by registration, not precedence."""

    @dispatch(precedence=1)
    def f(x: list[int]):
        return "first"

    @dispatch
    def f(x: list[int]):
        return "second"

    # The two signatures are below each other but not equal, since they differ in
    # precedence. Full resolution keeps the last registered one, and so must the
    # ordering, cold and warm.
    assert f([1]) == "second"
    assert f([1]) == "second"
    assert f._might_match_cache[(list,)][1]
    assert f._resolver.resolve(([1],)).implementation([1]) == "second"


def test_might_match_cache_leaves_a_large_bucket_unordered(dispatch):
    # Every class is a subclass of the previous one, so the methods do have a resolution
    # order, and only the limit keeps the bucket unordered.
    classes = [type("Big0", (), {})]
    for i in range(1, _MAX_ORDERED_METHODS + 1):
        classes.append(type(f"Big{i}", (classes[-1],), {}))
    f = None
    for i, c in enumerate(classes):

        def impl(x, _i=i):
            return _i

        impl.__name__ = "big"
        f = dispatch.multi(plum.Signature(list[c]))(impl)

    # Ordering is quadratic in the size of the bucket, so a large one is left to the
    # unique-match path and full resolution.
    assert len(f.methods) > _MAX_ORDERED_METHODS
    assert f([classes[0]()]) == 0
    assert not f._might_match_cache[(list,)][1]
    assert f([classes[-1]()]) == _MAX_ORDERED_METHODS


def test_might_match_cache_first_match_preserves_the_mro_fallback():
    # `["a"]` lands in the same bucket as `[1]` but matches nothing in it, so the
    # first-match path has to fall through to the walk up the MRO.
    sub = _MroSub()
    assert sub.f([1]) == "sub"
    assert sub.f(["a"]) == "base"
    assert sub.f(["a"]) == "base"


_FUZZ_HINTS = (
    list[int],
    list[str],
    list[object],
    list,
    tuple[int, ...],
    dict[str, int],
    Iterable[int],
    list[int] | int,
    Literal[1],
    int,
    object,
)

# Beartype checks a container by sampling an element, so a heterogeneous container
# would make `match` itself random and the comparison meaningless. Every container
# here is homogeneous.
_FUZZ_VALUES = (
    [],
    [1],
    [1, 2],
    ["a"],
    [[1]],
    (1, 2),
    (),
    {"a": 1},
    {"a": "b"},
    1,
    2,
    "a",
    object(),
)


def _fuzz_function(rng):
    """Build a function from a random set of methods over `_FUZZ_HINTS`.

    Returns the function and a map from each implementation to its index.
    """
    impls = {}
    f = None
    for i in range(rng.randint(1, 4)):

        def impl(*args, _i=i):
            return _i

        impl.__name__ = "fuzzed"
        types = [rng.choice(_FUZZ_HINTS) for _ in range(rng.randint(1, 2))]
        varargs = rng.choice(_FUZZ_HINTS) if rng.random() < 0.2 else plum.Missing
        signature = plum.Signature(
            *types, varargs=varargs, precedence=rng.choice((0, 0, 1))
        )
        if f is None:
            f = plum.Function(impl)
        f.register(impl, signature=signature, precedence=None)
        impls[impl] = i
    f._resolve_pending_registrations()
    return f, impls


def _resolved_index(f, args, impls):
    """The index of the method full resolution selects, using no cache at all."""
    return impls[f._resolver.resolve(args).implementation]


def _outcome(call, impls):
    """Run `call` and reduce whatever it does to a comparable value."""
    try:
        return ("value", call())
    except plum.AmbiguousLookupError as e:
        return ("ambiguous", tuple(sorted(impls[m.implementation] for m in e.methods)))
    except plum.NotFoundLookupError as e:
        return ("not found", tuple(sorted(impls[m.implementation] for m in e.methods)))


def test_might_match_cache_differential_fuzz():
    """Test that the might-match cache agrees with full resolution on random methods."""
    rng = random.Random(20240611)
    uncacheable = 0

    for _ in range(100):
        f, impls = _fuzz_function(rng)
        uncacheable += not f._resolver.is_cacheable

        for n in (1, 2, 3):
            for args in itertools.product(_FUZZ_VALUES, repeat=n):
                if n > 1 and rng.random() > 0.15:
                    continue

                # The reference: full resolution over every method, no cache at all.
                reference = _outcome(partial(_resolved_index, f, args, impls), impls)

                # Cold: every call rebuilds the bucket from scratch.
                f.clear_cache(reregister=False)
                cold = _outcome(partial(f, *args), impls)
                # Warm: the bucket built by the call above is reused.
                warm = _outcome(partial(f, *args), impls)

                assert cold == reference, (args, f.methods)
                assert warm == reference, (args, f.methods)

    # The fast paths under test only run for an uncacheable resolver, so the corpus
    # has to actually produce those.
    assert uncacheable > 60


def test_matchers_are_shared_across_might_match_cache_buckets(dispatch):
    """Test that buckets share one matcher per signature and arity."""

    @dispatch
    def f(x: list[int], y: object):
        return "list[int]"

    @dispatch
    def f(x: object, y: object):
        return "object"

    f([1], 1)
    f([1], "a")
    entries = [entry for bucket, _ in f._might_match_cache.values() for entry in bucket]
    assert len(entries) == 4
    assert len({id(match) for match, _, _ in entries}) == 2

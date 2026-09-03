__all__ = (
    "PromisedType",
    "ModuleType",
    "type_mapping",
    "resolve_type_hint",
    "is_faithful",
    "is_cacheable",
    "cache_key",
)

import abc
import enum
import sys
import typing
import warnings
from collections.abc import Callable, Hashable
from functools import lru_cache, reduce
from operator import or_
from types import GenericAlias, UnionType
from typing import (
    Annotated,
    Any,
    Literal,
    TypeGuard,
    TypeVar,
    cast,
    final,
    get_args,
    get_origin,
)

from beartype.door import TypeHint as TypeHintWrapper

from ._mypyc import mypyc_attr

T = TypeVar("T", bound="ResolvableType")


@mypyc_attr(native_class=False)
class ResolvableType(type):
    """A resolvable type that will resolve to `type` after `type` has been delivered via
    :meth:`.ResolvableType.deliver`. Before then, it will resolve to itself.

    Args:
        name (str): Name of the type to be delivered.
    """

    def __init__(self, name: str, /) -> None:
        type.__init__(self, name, (), {})
        self._type: type | None = None

    def __new__(cls: type[T], name: str) -> T:
        return type.__new__(cls, name, (), {})

    def deliver(self: T, delivered_type: type, /) -> T:
        """Deliver the type.

        Args:
            delivered_type (type): Type to deliver.

        Returns:
            :class:`ResolvableType`: `self`.
        """
        self._type = delivered_type
        return self

    def resolve(self: T) -> type | T:
        """Resolve the type.

        Returns:
            type: If no type has been delivered, this will return itself. If a type
                `type` has been delivered via :meth:`.ResolvableType.deliver`, this will
                return that type.
        """
        return self if self._type is None else self._type


@final
@mypyc_attr(native_class=False)
class PromisedType(ResolvableType):
    """A type that is promised to be available when you will you need it.

    Args:
        name (str, optional): Name of the type that is promised. Defaults to
            `"SomeType"`.
    """

    def __init__(self, name: str = "SomeType") -> None:
        ResolvableType.__init__(self, f"PromisedType[{name}]")
        self._name = name

    def __new__(cls, name: str = "SomeType") -> "PromisedType":
        # `ResolvableType.__new__` rather than `super().__new__` so `mypyc` can compile
        # this (it cannot generate `object.__new__` for a non-extension class).
        return ResolvableType.__new__(cls, f"PromisedType[{name}]")

    def __repr__(self) -> str:
        return f"<class 'plum.PromisedType[{self._name}]'>"


TModuleType = TypeVar("TModuleType", bound="ModuleType")


@final
@mypyc_attr(native_class=False)
class ModuleType(ResolvableType):
    """A type from another module.

    Args:
        module (str): Module that the type lives in.
        name (str): Name of the type that is promised.
        allow_fail (bool, optional): If the type is does not exist in `module`,
            do not raise an `AttributeError`.
        condition (Callable[[], bool], optional): A callable that can check a condition,
            like a package version. This callable will be run whenever `module` has been
            imported. Only if the callable returns `True`, `name` will be imported
            from `module`.
        faithful (bool, optional): If set, set the dunder `__faithful__` of the type to
            this value upon retrieval.
    """

    def __init__(
        self,
        module: str,
        name: str,
        *,
        allow_fail: bool = False,
        condition: Callable[[], bool] | None = None,
        faithful: bool | None = None,
    ) -> None:
        if module in {"__builtin__", "__builtins__"}:
            module = "builtins"
        super().__init__(f"ModuleType[{module}.{name}]")
        self._name = name
        self._module = module
        self._allow_fail = allow_fail
        self._condition = condition
        self._faithful = faithful

    def __new__(
        cls: type[TModuleType], module: str, name: str, **kwargs: object
    ) -> TModuleType:
        return ResolvableType.__new__(cls, f"ModuleType[{module}.{name}]")

    def deliver(self: TModuleType, delivered_type: type, /) -> TModuleType:
        return_value = super().deliver(delivered_type)
        if self._faithful is not None:
            # Only set `delivered_type.__faithful__` if it is not already set to a
            # different value.
            if (
                # Use `hasattr` instead of `_has_dunder_faithful` so `mypy` remains
                # aware that `delivered_type` is a `type` and won't complain about
                # `delivered_type.__name__`.
                hasattr(delivered_type, "__faithful__")
                and delivered_type.__faithful__ != self._faithful
            ):
                raise TypeError(
                    f"`{delivered_type.__name__}.__faithful__` is already set and "
                    f"would be changed by `{self.__name__}` to a different value."
                )
            delivered_type.__faithful__ = self._faithful  # type: ignore[attr-defined]
        return return_value

    def retrieve(self) -> bool:
        """Attempt to retrieve the type from the reference module.

        Returns:
            bool: Whether the retrieval succeeded.
        """
        if self._type is None and self._module in sys.modules:
            # If a condition is given, check the condition before attempting to import.
            if self._condition is not None and not self._condition():
                return False

            retrieved: object = sys.modules[self._module]
            for name in self._name.split("."):
                # If `retrieved` does not contain `name` and `self._allow_fail` is
                # set, then silently fail.
                if not hasattr(retrieved, name) and self._allow_fail:
                    return False
                retrieved = getattr(retrieved, name)
            # We expect this to be a type, so we cast it.
            self.deliver(cast(type, retrieved))
        return self._type is not None


def _is_hint(x: object) -> bool:
    """Check if an object is a type hint.

    Args:
        x (object): Object.

    Returns:
        bool: `True` if `x` is a type hint and `False` otherwise.
    """
    # On Python 3.10 and 3.11, `Annotated[t, ...]` has the module of `t`.
    if get_origin(x) is Annotated:
        return True
    try:
        if x.__module__ == "builtins" and type(x) is GenericAlias:
            # `x` is a subscripted built-in, e.g. `list[int]`.
            return True
        return x.__module__ in {
            "types",  # E.g., `int | float`
            "typing",
            "collections.abc",  # E.g., `Callable`
            "typing_extensions",
        }
    except AttributeError:
        return False


def _is_generic_hint(x: object, /) -> bool:
    """Check if an object is a parametrised :class:`typing.Generic` subclass.

    The test is that the origin is a class inheriting :class:`typing.Generic`, which
    is exactly the population whose parameter cannot be recovered from the value: such
    an instance records it in `__orig_class__` instead. Everything else is excluded by
    that same test rather than by name — the parametrised builtins (`list[int]`), the
    abstract base classes (`Sequence[int]`), `re.Pattern[str]` and
    `AbstractContextManager[int]` are not `Generic` subclasses and beartype checks
    them structurally, while `Annotated`, `Union`, `Optional`, `Literal` and
    `type[X]` have origins that are not classes at all. Plum's own parametric types
    have no origin.

    Deliberately *not* keyed on `__module__` (as :func:`_is_hint` is): a generic
    declared in an `exec`'d namespace, a doctest among them, reports its module as
    `builtins`, and its subscript is a `typing._GenericAlias`, so a module test
    mistakes it for a `typing` special form.

    Args:
        x (object): Object.

    Returns:
        bool: `True` if `x` is a parametrised user generic and `False` otherwise.
    """
    origin = get_origin(x)
    return (
        isinstance(origin, type)
        and issubclass(origin, typing.Generic)
        and get_args(x) != ()
    )


def _has_generic_hint(x: object, /) -> bool:
    """Check whether a parametrised user generic occurs anywhere in the hint `x`.

    This walks the arguments, so it also finds generics nested inside a union, an
    `Annotated`, or a parametrised builtin. It is computed once per signature, at
    registration, to keep the check off the matching path.

    Args:
        x (object): Type hint.

    Returns:
        bool: `True` if `x` contains a parametrised user generic.
    """
    if isinstance(x, type):
        # A parametrised generic is a `_GenericAlias`, never a class, and a class has
        # no arguments to recurse into. This is the common case at registration --
        # every plain annotation lands here -- and it skips two `typing` lookups.
        return False
    return _is_generic_hint(x) or any(_has_generic_hint(a) for a in get_args(x))


def _hashable(x: object | type) -> TypeGuard[Hashable]:
    """Check if an object is hashable.

    Args:
        x (object): Object to check.

    Returns:
        bool: `True` if `x` is hashable and `False` otherwise.
    """
    try:
        hash(x)
        return True
    except TypeError:
        return False


type_mapping: dict[type, type] = {}
"""dict: When running :func:`resolve_type_hint`, map keys in this dictionary to the
values."""


def resolve_type_hint(x: object, /) -> object:
    """Resolve all :class:`ResolvableType` in a type or type hint.

    The metadata of `Annotated` are left as they are.

    Args:
        x (type or type hint): Type hint.

    Returns:
        type or type hint: `x`, but with all :class:`ResolvableType`\\s resolved.
    """
    if _hashable(x) and isinstance(x, type) and x in type_mapping:
        return resolve_type_hint(type_mapping[x])
    elif _is_hint(x):
        origin = get_origin(x)
        args = get_args(x)
        if args == ():
            # `origin` might not make sense here. For example, `get_origin(Any)`
            # is `None`. Since the hint wasn't subscripted, the right thing is
            # to return the hint itself.
            return x
        if origin is UnionType:  # The new union syntax was used.
            return reduce(or_, (resolve_type_hint(arg) for arg in args))
        else:
            # Only resolve the first argument of `Annotated`: metadata are not hints.
            if origin is Annotated:
                args = (resolve_type_hint(args[0]), *args[1:])
            # Do not resolve the arguments for `Literal`s.
            elif origin is not Literal:
                resolved_args = resolve_type_hint(args)
                assert isinstance(resolved_args, tuple)
                args = resolved_args

            # Ensure origin is not `None` before indexing.
            assert origin is not None
            return origin[args]

    elif x is None or x is Ellipsis:
        return x

    elif isinstance(x, tuple):
        return tuple(resolve_type_hint(arg) for arg in x)
    elif isinstance(x, list):
        return [resolve_type_hint(arg) for arg in x]
    elif isinstance(x, type):
        if not isinstance(x, ResolvableType):
            return x
        elif isinstance(x, ModuleType) and not x.retrieve():
            # If the type could not be retrieved, then just return the
            # wrapper. Namely, `x.resolve()` will then return `x`, which
            # means that the below call will result in an infinite
            # recursion.
            return x

        return resolve_type_hint(x.resolve())

    # This sits below the plain-`type` case on purpose. `resolve_type_hint` runs twice
    # per call for any method with a return annotation (via `convert`), and a plain
    # type such as `int` is by far the commonest argument. Testing it here means such
    # a type returns above without ever paying for the origin lookup; a parametrised
    # user generic is not a `type`, so it still reaches this branch.
    elif _is_generic_hint(x):
        # A parametrised user generic, e.g. `Box[int]`. Rebuild it from its origin so
        # that a `ResolvableType` nested in its arguments is resolved too.
        origin = get_origin(x)
        assert origin is not None
        resolved_args = tuple(resolve_type_hint(arg) for arg in get_args(x))
        return origin[resolved_args]

    else:
        warnings.warn(
            f"Could not resolve the type hint of `{x}`. "
            f"I have ended the resolution here to not make your code break, but some "
            f"types might not be working correctly. "
            f"Please open an issue at https://github.com/beartype/plum.",
            stacklevel=2,
        )
    return x


def _substitute_any(hint: object, /) -> object:
    """Replace every `Any` in `hint` with `object`.

    For Plum's signature bookkeeping, `object` has exactly the ordering that `Any`
    should have: it is a subhint of nothing but itself, and everything is a subhint
    of it. Rewriting `Any` to `object` therefore leaves nesting and variance to
    `beartype`. A hint that cannot be rebuilt is returned unchanged.

    Args:
        hint (object): Already-resolved type hint.

    Returns:
        object: `hint` with every `Any` replaced by `object`.
    """
    if hint is Any:
        return object
    if isinstance(hint, list):
        # The parameters of a `Callable`.
        return [_substitute_any(arg) for arg in hint]
    origin = get_origin(hint)
    # `Literal`'s arguments are values, not hints, so they must not be rewritten.
    if origin is None or origin is Literal:
        return hint
    args = get_args(hint)
    new_args = tuple(_substitute_any(arg) for arg in args)
    if new_args == args:
        return hint
    try:
        if origin is UnionType:
            # `types.UnionType` cannot be subscripted.
            return reduce(or_, new_args)
        return origin[new_args]
    except Exception:
        return hint


class _OpaqueHint:
    """Fallback for a hint `beartype.door.TypeHint` refuses to wrap, e.g. a Sphinx
    `autodoc_mock_imports` placeholder. Compares equal only to another opaque
    wrapper around an equal hint, and is a subhint of nothing else. See GitHub
    discussion #298.

    Args:
        hint (object): Hint that `beartype.door.TypeHint` cannot wrap.
    """

    def __init__(self, hint: object, /) -> None:
        self._hint = hint

    def __eq__(self, other: object, /) -> bool:
        return isinstance(other, _OpaqueHint) and self._hint == other._hint

    def __le__(self, other: object, /) -> bool:
        return self == other

    # `beartype.door.TypeHint.__le__` returns `NotImplemented` for a non-`TypeHint`
    # operand rather than raising, so `TypeHintWrapper(...) <= _OpaqueHint(...)` falls
    # back to this reflected method; without it, Python raises `TypeError`.
    def __ge__(self, other: object, /) -> bool:
        return self == other


def _wrap_type_hint_uncached(hint: object, /) -> TypeHintWrapper | _OpaqueHint:
    try:
        return TypeHintWrapper(_substitute_any(hint))
    except Exception:
        warnings.warn(
            f"Could not wrap the type hint `{hint}` for comparison. "
            f"I have fallen back to comparing it for equality only, so methods with "
            f"this type hint might not be ordered correctly. "
            f"Please open an issue at https://github.com/beartype/plum.",
            stacklevel=2,
        )
        return _OpaqueHint(hint)


_wrap_type_hint_cached = lru_cache(maxsize=4096)(_wrap_type_hint_uncached)


def _wrap_type_hint(hint: object, /) -> TypeHintWrapper | _OpaqueHint:
    """Wrap `hint` for comparison, replacing every `Any` by `object`.

    `Signature` comparison wraps the same fixed hints on every uncached dispatch, so
    the rewrite and `beartype`'s own wrapper lookup would otherwise repeat per call.

    Args:
        hint (object): Already-resolved type hint.

    Returns:
        TypeHintWrapper | _OpaqueHint: Wrapped hint, or an `_OpaqueHint` if `beartype`
            cannot wrap `hint`.
    """
    # The same hints are compared over and over, so cache the wrapper. Not every hint
    # is hashable, e.g. `Annotated[int, {"a": 1}]`, so only cache when possible.
    try:
        return _wrap_type_hint_cached(hint)
    except TypeError:
        # Cannot hash `hint`.
        return _wrap_type_hint_uncached(hint)


def _type_hint_le(x: object, y: object, /) -> bool:
    """Check whether `x` is a subhint of `y`, where `Any` is only a subhint of itself.

    Since `beartype` 0.23, `is_subhint(Any, T)` is `True` for every `T`, which would
    make an unannotated (`Any`-typed) parameter as specific as any concrete type. See
    https://github.com/beartype/plum/issues/295. For Plum's signature bookkeeping, `Any`
    must instead be the unique least specific type. This check therefore differs from
    `beartype.door.TypeHint(x) <= TypeHint(y)` in exactly one respect: a root `Any` is
    only a subhint of `Any`, and a nested `Any` is rewritten to `object` by
    `_substitute_any`, which reproduces `beartype<0.23`.

    The difference is permanent: `beartype` made `Any` a subhint of everything by
    design, see https://github.com/beartype/beartype/pull/616.

    Args:
        x (object): First, already-resolved type hint.
        y (object): Second, already-resolved type hint.

    Returns:
        bool: Whether `x` is a subhint of `y`.
    """
    if x is Any:
        return y is Any
    if y is Any:
        return True
    return bool(_wrap_type_hint(x) <= _wrap_type_hint(y))


def _type_hint_eq(x: object, y: object, /) -> bool:
    """Check whether `x` and `y` are the same hint, where `Any` equals only itself.

    See `_type_hint_le`.

    Args:
        x (object): First, already-resolved type hint.
        y (object): Second, already-resolved type hint.

    Returns:
        bool: Whether `x` and `y` denote the same type.
    """
    # `_substitute_any` maps a root `Any` to `object`, so `Any` must be compared here.
    if x is Any or y is Any:
        return x is y
    # Equal hints share one cached wrapper, unless they are unhashable.
    wx, wy = _wrap_type_hint(x), _wrap_type_hint(y)
    if wx is wy:
        return True
    # In `beartype` 0.23.0 and 0.23.1, `TypeHintWrapper.__eq__` ignores the origin of
    # subscripted generics, so `B[int] == Sub[int]`, also when nested, as in
    # `list[B[int]] == list[Sub[int]]`. Confirm with `<=` both ways, which does compare
    # origins. Remove this once those versions are no longer supported. See
    # https://github.com/beartype/beartype/issues/745.
    return bool(wx == wy and wx <= wy and wy <= wx)


def is_faithful(x: object, /) -> bool:
    """Check whether a type hint is faithful.

    A type or type hint `t` is defined _faithful_ if, for all `x`, the following holds
    true::

        isinstance(x, t) == issubclass(type(x), t)

    You can control whether types are faithful or not by setting the attribute
    `__faithful__`::

        class UnfaithfulType:
            __faithful__ = False

    Every faithful type is cacheable. See :func:`is_cacheable`.

    Args:
        x (type or type hint): Type hint.

    Returns:
        bool: Whether `x` is faithful or not.
    """
    return _is_faithful(resolve_type_hint(x))


UNION_TYPES = (typing.Union, UnionType, typing.Optional)


class _SupportsDunderFaithful(typing.Protocol):
    __faithful__: bool


def _has_dunder_faithful(x: type, /) -> TypeGuard[_SupportsDunderFaithful]:
    """Check whether `x` has the `__faithful__` attribute."""
    return hasattr(x, "__faithful__")


def _is_faithful(x: object, /) -> bool:
    if _is_hint(x):
        origin = get_origin(x)
        args = get_args(x)
        if args == ():
            # Unsubscripted type hints tend to be faithful. For example, `Any`,
            # `List`, `Tuple`, `Dict`, `Callable`, and `Generator` are. When we
            # come across a counter-example, we will refine this logic.
            #
            # The exception is `tuple[()]`, which matches only the empty tuple, but
            # from Python 3.11 `get_args` returns `()` for it. Unlike `typing.Tuple`,
            # it has `__args__`.
            return not (origin is tuple and hasattr(x, "__args__"))

        if origin in UNION_TYPES:
            return all(is_faithful(arg) for arg in args)

        return False

    elif x is None or x is Ellipsis:
        return True

    elif isinstance(x, (tuple, list)):
        return all(is_faithful(arg) for arg in x)
    elif isinstance(x, type):
        if _has_dunder_faithful(x):
            return x.__faithful__
        else:
            # This is the fallback method. Check whether `__instancecheck__` is default
            # or not. If it is, assume that it is faithful.
            return type(x).__instancecheck__ in {
                type.__instancecheck__,
                abc.ABCMeta.__instancecheck__,
            }
    elif _is_generic_hint(x):
        # A parametrised user generic, like `Box[int]`, is not faithful, but it is
        # cacheable. See `_is_cacheable`.
        return False
    else:
        warnings.warn(
            f"Could not determine whether `{x}` is faithful or not. "
            f"I have concluded that the type is not faithful, so your code might run "
            f"with subpar performance. "
            f"Please open an issue at https://github.com/beartype/plum.",
            stacklevel=2,
        )
    return False


def is_cacheable(x: object, /) -> bool:
    """Check whether a type hint is cacheable.

    A type or type hint `t` is defined _cacheable_ if, for all `x`, whether `x` matches
    `t` depends only on `cache_key(x, literals, generic)`, where `literals` holds all
    `Literal` values in `t` and `generic` is whether `t` contains a parametrised user
    generic. Every faithful type is cacheable.

    Args:
        x (type or type hint): Type hint.

    Returns:
        bool: Whether `x` is cacheable or not.
    """
    return _is_cacheable(resolve_type_hint(x))


def _is_cacheable(x: object, /) -> bool:
    if _is_hint(x) and get_args(x) != ():
        origin = get_origin(x)
        if origin is type:
            # `is_bearable(x, type[t2])` requires `isinstance(x, type)`: only a class
            # can match, so e.g. `list[int]` does not match `type[list]`. A class `t1`
            # matches if `issubclass(t1, t2)`. Only a faithful `t2` is accepted, e.g. a
            # class or a union of classes. Whether `t1` matches then depends only on
            # `t1` itself, which `cache_key` keys by identity.
            return all(_is_faithful(arg) for arg in get_args(x))
        if origin is Literal:
            # `x` can only match a `Literal` that holds a value equal to `x`. For such
            # an `x`, `cache_key` holds `x` itself and not only `type(x)`.
            return True
        if origin in UNION_TYPES:
            return all(_is_cacheable(arg) for arg in get_args(x))
    if isinstance(x, (tuple, list)):
        return all(_is_cacheable(arg) for arg in x)
    if _is_generic_hint(x):
        # Matched by `__orig_class__`, which `cache_key` captures, or else by `type(x)`.
        # See `is_bearable_with_orig`.
        return True
    return _is_faithful(x)


def _cacheable_generalisation(x: object, /) -> object:
    """Get a cacheable type hint that matches at least the objects that `x` matches.

    For example, `list[int]` becomes `list`. If `x` is cacheable, this is `x` itself.

    Args:
        x (type or type hint): Resolved type hint.

    Returns:
        type or type hint: Cacheable type hint.
    """
    if _is_cacheable(x):
        return x
    origin = get_origin(x)
    if origin in UNION_TYPES:
        return reduce(or_, map(_cacheable_generalisation, get_args(x)))
    if origin is Annotated:
        # The metadata can only rule out further objects.
        return _cacheable_generalisation(get_args(x)[0])
    if isinstance(origin, type):
        # Whatever matches `list[int]` is a `list`.
        return _cacheable_generalisation(origin)
    return object


class _Identity:
    """Wrapper that hashes by `id` and compares by identity.

    Args:
        obj (object): Object to wrap.
    """

    __slots__ = ("obj",)

    def __init__(self, obj: object, /) -> None:
        # Hold `obj` itself, so that its `id` is not reused while the wrapper exists.
        self.obj = obj

    def __hash__(self) -> int:
        return id(self.obj)

    def __eq__(self, other: object, /) -> bool:
        return type(other) is _Identity and self.obj is other.obj


def _literals(x: object, /) -> frozenset[object]:
    """Collect all `Literal` values in a resolved type hint.

    Args:
        x (type or type hint): Resolved type hint.

    Returns:
        frozenset: All `Literal` values in `x`.
    """
    if _is_hint(x):
        if get_origin(x) is Literal:
            return frozenset(get_args(x))
        return frozenset().union(*map(_literals, get_args(x)))
    if isinstance(x, (tuple, list)):
        return frozenset().union(*map(_literals, x))
    return frozenset()


_LITERAL_TYPES: frozenset[type] = frozenset({bool, int, str, bytes, type(None)})
"""frozenset: Exact types whose values a `Literal` can hold."""

_LITERAL_BASES: tuple[type, ...] = (int, str, bytes, enum.Enum)
"""tuple: Bases whose instances can match a `Literal`. `bool` and `NoneType` cannot be
subclassed."""


def cache_key(
    x: object, /, literals: frozenset[object] = frozenset(), generic: bool = False
) -> tuple[object, ...]:
    """Get a cache key for `x`.

    If `is_cacheable(t)`, `literals` contains all `Literal` values in `t`, and
    `generic` is true if `t` contains a parametrised user generic, then whether `x`
    matches `t` depends only on `cache_key(x, literals, generic)`.

    Args:
        x (object): Object.
        literals (frozenset, optional): All `Literal` values to account for. Defaults to
            `frozenset()`.
        generic (bool, optional): Whether to account for parametrised user generics.
            Defaults to `False`.

    Returns:
        tuple: Cache key.
    """
    return _bound_key(literals, generic)(x)


def _bound_key(
    literals: frozenset[object], generic: bool, /
) -> Callable[[object], tuple[object, ...]]:
    """Get `cache_key` with `literals` and `generic` bound.

    Args:
        literals (frozenset): All `Literal` values to account for.
        generic (bool): Whether to account for parametrised user generics.

    Returns:
        Callable[[object], tuple]: Function that computes
            `cache_key(x, literals, generic)`.
    """

    def key(x: object, /) -> tuple[object, ...]:
        tx = type(x)

        # `Literal`, where `x` is of a built-in type that a `Literal` can hold: `x` can
        # only match a `Literal` that holds a value equal to `x`. For these types, equal
        # values have equal hashes, so `x in literals` tells whether `x` can match any
        # `Literal`. Key `x` by its value only if it can, so that all other values of
        # `type(x)` share one entry.
        if tx in _LITERAL_TYPES:
            return tx, (x if x in literals else None)

        # `type[t]`: `x` can only match `type[t]` if it is a class, i.e.
        # `isinstance(x, type)`, see `_is_cacheable`. Key a class by identity, since
        # matching `type[t]` depends on the class itself. A class whose metaclass is
        # `type` already hashes by `id` and compares by identity. Any other metaclass
        # can make distinct classes compare equal or make a class unhashable, so wrap
        # such a class in `_Identity`.
        if isinstance(x, type):
            return tx, (x if tx is type else _Identity(x))

        # `Literal`, where `x` is an enum member or an instance of a subclass of `int`,
        # `str` or `bytes`: such an `x` can match a `Literal` too, but its `__eq__` and
        # `__hash__` are user code, so `x in literals` cannot be trusted. Key it by
        # identity.
        if literals and isinstance(x, _LITERAL_BASES):
            return tx, _Identity(x)

        # A parametrised user generic is matched by `__orig_class__`, or by `type(x)`
        # if `x` has none. See `is_bearable_with_orig`. A parametrisation with
        # unhashable arguments, like `Box[Annotated[int, {"a": 1}]]`, is keyed by
        # identity.
        if generic:
            orig = getattr(x, "__orig_class__", None)
            if orig is not None:
                return tx, (orig if _hashable(orig) else _Identity(orig))

        # Faithful types: any other `x` can only match a faithful type `t`, which it
        # does if `issubclass(tx, t)`, so `tx` suffices.
        return tx, None

    return key

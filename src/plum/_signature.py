"""Signature and utilities for extracting signatures from callables."""

__all__ = ("Signature", "append_default_args", "inspect_signature")

import inspect
import operator
from collections.abc import Callable, Iterable
from typing import Any, ClassVar, get_type_hints
from typing_extensions import Self

from rich.console import Console, ConsoleOptions
from rich.segment import Segment

from beartype.peps import resolve_pep563 as beartype_resolve_pep563

from ._bear import is_bearable, is_bearable_with_orig
from ._type import (
    _cacheable_generalisation,
    _has_generic_hint,
    _is_cacheable,
    _is_faithful,
    _literals,
    _type_hint_eq,
    _type_hint_le,
    resolve_type_hint,
)
from ._util import (
    Comparable,
    Missing,
    TypeHint,
    _MissingType,
    wrap_lambda,
)
from .repr import repr_short, rich_repr


@rich_repr
class Signature(Comparable):
    """Object representing a call signature that may be used to dispatch a function
    call.

    This object differs structurally from the return value of :func:`inspect.signature`
    as it only contains information necessary for performing dispatch.

    For example, for the current implementation of Plum, which does not dispatch on
    keyword arguments, those are left out of this signature object. Similarly, return
    type information and argument names are not present.

    Attributes:
        types (tuple[:obj:`.TypeHint`, ...]): Types of the call signature.
        varargs (type or :class:`.util.Missing`): Type of the variable number of
            arguments.
        has_varargs (bool): Whether `varargs` is not :class:`.util.Missing`.
        precedence (int): Precedence.
        is_faithful (bool): Whether this signature only uses faithful types.
        is_cacheable (bool): Whether this signature only uses cacheable types.
        literals (frozenset): All `Literal` values in the types.
        cacheable_generalisation (:class:`Signature`): Cacheable signature that
            matches at least the values that this signature matches. This signature
            itself if it is cacheable.
        has_generic (bool): Whether the types contain a parametrised user generic.
    """

    _default_varargs: ClassVar = Missing
    _default_precedence: ClassVar[int] = 0

    __slots__: tuple[str, ...] = (
        "types",
        "varargs",
        "precedence",
        "is_faithful",
        "is_cacheable",
        "literals",
        "cacheable_generalisation",
        "has_generic",
        "_check",
        "_matchers",
    )

    def __init__(
        self,
        *types: TypeHint,
        # Not `_default_varargs`/`_default_precedence`: built with `mypy` 1.18 or 1.19,
        # the compiled module fails on import with a `KeyError` for those names.
        varargs: TypeHint | _MissingType = Missing,
        precedence: int = 0,
    ) -> None:
        """Instantiate a signature, which contains exactly the information necessary for
        dispatch.

        Args:
            *types (:obj:`.TypeHint`): Types of the arguments.
            varargs (:obj:`.TypeHint`, optional): Type of the variable arguments.
            precedence (int, optional): Precedence. Defaults to `0`.
        """
        self.types = types
        self.varargs = varargs
        self.precedence = precedence

        all_types = types if self.varargs is Missing else (*types, self.varargs)
        resolved = [resolve_type_hint(t) for t in all_types]
        self.is_faithful = all(_is_faithful(t) for t in resolved)
        # A faithful signature is cacheable, so only look at the types again if not.
        self.is_cacheable = self.is_faithful or all(_is_cacheable(t) for t in resolved)
        self.literals: frozenset[object] = frozenset().union(*map(_literals, resolved))
        # A faithful signature contains no user generic.
        self.has_generic = not self.is_faithful and any(
            _has_generic_hint(t) for t in resolved
        )
        # Only a user generic needs `is_bearable_with_orig`.
        self._check: Callable[[object, TypeHint], bool] = (
            is_bearable_with_orig if self.has_generic else is_bearable
        )
        # Bound matchers, by arity; see `_matcher`. `None` until one is asked for,
        # since only the might-match cache of an uncacheable function uses them.
        self._matchers: dict[int, Callable[[tuple[object, ...]], bool]] | None = None
        self.cacheable_generalisation: Signature
        if self.is_cacheable:
            self.cacheable_generalisation = self
        else:
            general = [_cacheable_generalisation(t) for t in resolved]
            if self.varargs is Missing:
                self.cacheable_generalisation = Signature(
                    *general, precedence=precedence
                )
            else:
                self.cacheable_generalisation = Signature(
                    *general[:-1], varargs=general[-1], precedence=precedence
                )

    @staticmethod
    def from_callable(f: Callable[..., Any], precedence: int = 0) -> "Signature":
        """Construct a signature from a callable.

        Args:
            f (Callable): Callable.
            precedence (int, optional): Precedence. Defaults to 0.

        Returns:
            :class:`Signature`: Signature for `f`.
        """
        types, varargs = _extract_signature(f)
        return Signature(
            *types,
            varargs=varargs,
            precedence=precedence,
        )

    @property
    def has_varargs(self) -> bool:
        return self.varargs is not Missing

    def __copy__(self) -> Self:
        cls = type(self)
        copy = cls.__new__(cls)
        for attr in self.__slots__:
            setattr(copy, attr, getattr(self, attr))

        return copy

    def __rich_console__(
        self, console: Console, options: ConsoleOptions, /
    ) -> Iterable[Segment]:
        yield Segment("Signature(")
        show_comma = True
        if self.types:
            yield Segment(", ".join(map(repr_short, self.types)))
        if self.varargs != Signature._default_varargs:
            if show_comma:
                yield Segment(", ")
            yield Segment("varargs=" + repr_short(self.varargs))
        if self.precedence != Signature._default_precedence:
            if show_comma:
                yield Segment(", ")
            yield Segment("precedence=" + repr(self.precedence))
        yield Segment(")")

    def __eq__(self, other: Any, /) -> bool:
        if not isinstance(other, Signature):
            return False

        # Comparing types is expensive, so first rule out the cheap differences.
        if (
            len(self.types) != len(other.types)
            or (self.varargs is Missing) != (other.varargs is Missing)
            or self.precedence != other.precedence
        ):
            return False

        # We don't need to check faithfulness, because that is automatically
        # derived from the arguments.
        #
        # Use `_type_hint_eq` rather than comparing `TypeHintWrapper`s directly
        # so that `Any` only equals `Any` itself; see its docstring.
        types_equal = all(
            _type_hint_eq(x, y) for x, y in zip(self.types, other.types, strict=True)
        )
        # By the check above, either both have varargs or neither does.
        varargs_equal = self.varargs is Missing or _type_hint_eq(
            self.varargs, other.varargs
        )
        return types_equal and varargs_equal

    def __hash__(self) -> int:
        return hash((Signature, *self.types, self.varargs))

    def expand_varargs(self, n: int) -> tuple[TypeHint, ...]:
        """Expand variable arguments.

        Args:
            n (int): Desired number of types.

        Returns:
            tuple[type, ...]: Expanded types.
        """
        if self.has_varargs:
            expansion_size = max(n - len(self.types), 0)
            return self.types + (self.varargs,) * expansion_size
        else:
            return self.types

    def __le__(self, other: object, /) -> bool:
        if not isinstance(other, Signature):
            return NotImplemented
        # If the number of types of the signatures are unequal, then the signature
        # with the fewer number of types must be expanded using variable arguments.
        if not (
            len(self.types) == len(other.types)
            or (len(self.types) > len(other.types) and other.has_varargs)
            or (len(self.types) < len(other.types) and self.has_varargs)
        ):
            return False

        # Expand the types and compare. We implement the subset relationship,
        # but, very importantly, deviate from the subset relationship in exactly
        # one place.
        self_types = self.expand_varargs(len(other.types))
        other_types = other.expand_varargs(len(self.types))
        # As in `__eq__`, use `_type_hint_eq` so that `Any` only equals `Any`
        # itself; see its docstring.
        if all(
            _type_hint_eq(x, y) for x, y in zip(self_types, other_types, strict=True)
        ):
            if self.has_varargs and other.has_varargs:
                return _type_hint_le(self.varargs, other.varargs)

            # Having variable arguments makes you slightly larger.
            elif self.has_varargs:
                return False
            elif other.has_varargs:
                return True

            else:
                return True

        # As above, use `_type_hint_le` so that `Any` is only a subhint of `Any`
        # itself; see its docstring.
        elif all(
            _type_hint_le(x, y) for x, y in zip(self_types, other_types, strict=True)
        ):
            # In this case, we have that `other >= self` is `False`, so returning `True`
            # gives that `other < self` and returning `False` gives that `other` cannot
            # be compared to `self`. Regardless of the return value, `other != self`.

            if self.has_varargs and other.has_varargs:
                # TODO: This implements the subset relationship. However, if the
                #       variable arguments are not used, then this may unnecessarily
                #       return `False`. For example, `(int, *A)` would not be
                #       comparable to `(Number, *B)`. However, if the argument given
                #       is `1.0`, then reasonably the variable arguments should be
                #       ignored and `(int, *A)` should be considered more specific
                #       than `(Number, *B)`.
                return _type_hint_le(self.varargs, other.varargs)

            elif self.has_varargs:
                # Previously, this returned `False`, which would implement the subset
                # relationship. We now deviate from the subset relationship! The
                # rationale for this is as follows.
                #
                # A non-variable-arguments signature is compared to a variable-arguments
                # signature only to determine which is more specific. At this point, the
                # non-variable-arguments signature has number of types equal to the
                # number of arguments given to the function, so any additional variable
                # arguments are not necessary. Hence, we ignore the additional
                # variable arguments in the comparison and return correctly `True`. For
                # example, `(int, *int)` would be more specific than `(Number)`.
                return True
            elif other.has_varargs:
                return True

            else:
                return True

        else:
            return False

    def is_comparable(self, other: object, /) -> bool:
        """Check whether this signature is comparable with another one.

        Args:
            other (object): Object to check comparability with.

        Returns:
            bool: Whether this signature is comparable with `other`.
        """
        # Same as `Comparable.is_comparable`, but without the two calls of `__eq__`
        # that `<` and `>` make there.
        return isinstance(other, Signature) and (self <= other or other <= self)

    def match(self, values: tuple[object, ...], /) -> bool:
        """Check whether values match the signature.

        Args:
            values (tuple): Values.

        Returns:
            bool: `True` if `values` match this signature and `False` otherwise.
        """
        # `values` must either be exactly many as `self.types`. If there are more
        # `values`, then there must be variable arguments to cover the arguments.
        if not (
            len(self.types) == len(values)
            or (len(self.types) < len(values) and self.has_varargs)
        ):
            return False
        else:
            types = self.expand_varargs(len(values))
            check = self._check
            return all(check(v, t) for v, t in zip(values, types, strict=True))

    def compute_distance(self, values: tuple[object, ...], /) -> int:
        """For given values, computes the edit distance between these vales and this
        signature.

        Args:
            values (tuple[object, ...]): Values.

        Returns:
            int: Edit distance.
        """
        n = len(values)
        types = self.expand_varargs(n)

        # Count one for every extra or missing argument.
        distance: int = abs(len(types) - n)

        # Additionally count one for every mismatching value above the
        # extra/missing arguments. There can be fewer types than values.
        check = self._check
        for v, t in zip(values, types, strict=False):
            if not check(v, t):
                distance += 1

        return distance

    def compute_mismatches(
        self, values: tuple[object, ...], /
    ) -> tuple[frozenset[int], bool]:
        """For given `values`, find the indices of the arguments that are mismatched.
        Also return whether the varargs is matched.

        Args:
            values (tuple[object, ...]): Values.

        Returns:
            frozenset[int]: Indices of invalid values.
            bool: Whether the varargs was matched or not.
        """
        types = self.expand_varargs(len(values))

        n_types = len(self.types)
        mismatches = set()
        # By default, the varargs are matched. Only return that it is mismatched if
        # there is an explicit mismatch.
        varargs_matched = True

        check = self._check
        for i, (v, t) in enumerate(zip(values, types, strict=False)):
            if not check(v, t):
                if i < n_types:
                    mismatches.add(i)
                else:
                    varargs_matched = False

        return frozenset(mismatches), varargs_matched


def _matcher(signature: Signature, n: int, /) -> Callable[[tuple[object, ...]], bool]:
    """:func:`_bind_matcher`, memoised on the signature and the arity.

    Many might-match buckets hold the same method at the same arity. This lets them
    share a matcher.

    Args:
        signature (:class:`Signature`): Signature to bind a matcher for.
        n (int): Number of values the matcher will be given.

    Returns:
        function: Callable that takes a tuple of `n` values and returns whether they
            match `signature`.
    """
    cache = signature._matchers
    if cache is None:
        cache = signature._matchers = {}
    bound = cache.get(n)
    if bound is None:
        bound = cache[n] = _bind_matcher(signature, n)
    return bound


def _bind_matcher(
    signature: Signature, n: int, /
) -> Callable[[tuple[object, ...]], bool]:
    """Bind :meth:`Signature.match` to tuples of exactly `n` values.

    The arity check and the expansion of the variable arguments are done once, here,
    rather than on every call.

    This is not a method, because `mypyc` crashes on a closure in a method of a class
    with a decorator it does not know, and :class:`Signature` has
    :func:`.repr.rich_repr`.

    Args:
        signature (:class:`Signature`): Signature to bind a matcher for.
        n (int): Number of values the matcher will be given.

    Returns:
        function: Callable that takes a tuple of `n` values and returns whether they
            match `signature`.
    """
    k = len(signature.types)
    if not (k == n or (k < n and signature.has_varargs)):
        return lambda values: False
    types = signature.expand_varargs(n)
    check = signature._check
    if n == 1:
        # By far the most common arity, and worth not paying a `zip` for.
        (t,) = types
        return lambda values: check(values[0], t)
    return lambda values: all(check(v, t) for v, t in zip(values, types, strict=True))


def inspect_signature(f: Callable[..., Any], /) -> inspect.Signature:
    """Wrapper of :func:`inspect.signature` which adds support for certain non-function
    objects.

    Args:
        f (object): Function-like object.

    Returns:
        object: Signature.
    """
    if isinstance(f, (operator.itemgetter, operator.attrgetter)):
        f = wrap_lambda(f)
    return inspect.signature(f)


def resolve_pep563(f: Callable[..., Any], /) -> None:
    """Utility function to resolve PEP563-style annotations and make editable.

    This function mutates `f`, or the function it wraps.

    Args:
        f (Callable): Function whose annotations should be resolved.
    """
    # Get the function whose annotations `inspect.signature` reads. For a wrapper, this
    # is the wrapped function, unless the wrapper has a `__signature__`.
    f = inspect.unwrap(f, stop=lambda g: hasattr(g, "__signature__"))

    # Resolve its annotations. `beartype` can only do this for a function.
    if inspect.isroutine(f) and hasattr(f, "__annotations__"):
        beartype_resolve_pep563(f)  # This mutates `f`.
        # Override the `__annotations__` attribute, since `resolve_pep563` modifies
        # `f` too.
        for k, v in get_type_hints(f, include_extras=True).items():
            f.__annotations__[k] = v


def _extract_signature(
    f: Callable[..., Any], /, precedence: int = 0
) -> tuple[list[TypeHint], TypeHint | _MissingType]:
    """Extract the signature from a function.

    Args:
        f (function): Function to extract signature from.
        precedence (int, optional): Precedence of the method.

    Returns:
        tuple: A tuple of (types_list, varargs).
    """
    resolve_pep563(f)

    # Extract specification.
    sig = inspect_signature(f)

    # Get types of arguments.
    types: list[TypeHint] = []
    varargs: TypeHint | _MissingType = Missing
    for arg in sig.parameters:
        p = sig.parameters[arg]

        # Parse and resolve annotation.
        if p.annotation is inspect.Parameter.empty:
            annotation: TypeHint = Any
        else:
            annotation = resolve_type_hint(p.annotation)

        # Stop once we have seen all positional parameter without a default value.
        if p.kind in {p.KEYWORD_ONLY, p.VAR_KEYWORD}:
            break

        if p.kind == p.VAR_POSITIONAL:
            # Parameter indicates variable arguments.
            varargs = annotation
        else:
            # Parameter is a regular positional parameter.
            types.append(annotation)

        # If there is a default parameter, make sure that it is of the annotated type.
        default_is_empty = p.default is inspect.Parameter.empty
        if not default_is_empty and not is_bearable(p.default, annotation):
            raise TypeError(
                f"Default value `{p.default}` is not an instance "
                f"of the annotated type `{repr_short(annotation)}`."
            )

    return types, varargs


def append_default_args(signature: Signature, f: Callable[..., Any]) -> list[Signature]:
    """Returns a list of signatures of function `f`, where those signatures are derived
    from the input arguments of `f` by treating every non-keyword-only argument with a
    default value as a keyword-only argument turn by turn.

    Args:
        f (function): Function to extract default arguments from.
        signature (:class:`.signature.Signature`): Signature of `f` from which to
            remove default arguments.

    Returns:
        list[:class:`.signature.Signature`]: List of signatures excluding from no to all
            default arguments.
    """
    # Extract specification.
    f_signature = inspect_signature(f)

    signatures = [signature]

    arg_names = list(f_signature.parameters.keys())[: len(signature.types)]
    # We start at the end and, once we reach non-keyword-only arguments, delete the
    # argument with defaults values one by one. This generates a sequence of signatures,
    # which we return.
    arg_names.reverse()

    for arg in arg_names:
        p = f_signature.parameters[arg]

        # Ignore variable arguments and keyword arguments.
        if p.kind in {p.VAR_KEYWORD, p.KEYWORD_ONLY}:
            continue

        # Stop when non-variable arguments without a default are reached.
        if p.kind != p.VAR_POSITIONAL and p.default is inspect.Parameter.empty:
            break

        # Skip variable arguments. These will always be removed.
        if p.kind == p.VAR_POSITIONAL:
            continue

        # Remove the last positional argument. As specified above, these additional
        # signatures never have variable arguments. Build a new signature rather than
        # change a copy, so that the attributes derived from the types are updated.
        previous = signatures[-1]
        signatures.append(
            Signature(*previous.types[:-1], precedence=previous.precedence)
        )

    return signatures

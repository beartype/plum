__all__ = ("Function",)

import inspect
import os
import textwrap
import threading
import weakref
from collections.abc import Callable, Iterator
from copy import copy
from types import MethodType
from typing import Any, ClassVar, Protocol, TypeVar, overload
from typing_extensions import Self

from ._async import _async_return_conversion
from ._method import Method, MethodList
from ._mypyc import NativeBase, mypyc_attr
from ._resolver import (
    AmbiguousLookupError,
    NotFoundLookupError,
    Resolver,
    _unwrap_invoked_methods,
    resolution_order,
)
from ._signature import Signature, _matcher, append_default_args
from ._type import resolve_type_hint
from ._util import TypeHint
from ._wraps import update_wrapper, update_wrapper_names

_LITERAL_CACHE_LIMIT = 4096
"""int: Maximum number of cache entries of a function that dispatches on `Literal`.

Such a function keys an instance of a subclass of `int`, `str` or `bytes` by identity,
so a new entry could be added for every call. When the limit is reached, the cache is
emptied."""

_MIGHT_MATCH_CACHE_LIMIT = 4096
"""int: Maximum number of entries in the might-match cache of a function.

The might-match cache maps the cache keys of arguments to the methods that are not
ruled out for them. It can grow with the product of the numbers of keys passed for each
argument. When the limit is reached, the cache is emptied."""

# Annotated (not left to inference as `None`) so a `mypyc`-compiled `_function` accepts
# the external assignment `plum._function._promised_convert = convert` in `_promotion`.
_promised_convert: Callable[..., Any] | None = None
"""function or None: This will be set to :func:`.parametric.convert`."""

SomeExceptionType = TypeVar("SomeExceptionType", bound=Exception)


_identity_conversions: dict[tuple[type, TypeHint], bool] = {}
"""dict[tuple[type, TypeHint], bool]: Whether :func:`convert` can be skipped for a
`(type(obj), target_type)` pair. `False` means that this cannot be decided from the
types alone, and a missing entry means that the pair has not been analysed yet.

Written by :func:`plum.convert`, which decides what is recordable; read here because
this is the hot path. Same staleness contract as :attr:`Function._cache`: mutating a
type's meaning in place needs `clear_all_cache`."""


def _convert(obj: Any, target_type: TypeHint, /) -> Any:
    """Convert an object to a particular type. Only converts if `target_type` is set.

    Args:
        obj (object): Object to convert.
        target_type (type): Type to convert to.

    Returns:
        object: `object_to_covert` converted to type of `obj_from_target`.
    """
    if target_type is Any:
        return obj
    # Skip `convert` entirely when it is known to be the identity for this pair. An
    # unhashable `target_type` raises here instead of below, as it always has.
    if _identity_conversions.get((type(obj), target_type)):
        return obj
    assert _promised_convert is not None
    return _promised_convert(obj, target_type)


_owner_transfer: dict[type, type] = {}
"""dict[type, type]: When the keys of this dictionary are detected as the owner of
a function (see :meth:`Function.owner`), make the corresponding value the owner."""


class _InvokedMethod(NativeBase):
    """Run the resolved `method` and convert the result.

    Callable returned by :meth:`Function.invoke`.
    """

    def __init__(
        self, f: Callable[..., Any], method: Callable[..., Any], return_type: TypeHint
    ) -> None:
        self._method = method
        self._return_type = return_type
        update_wrapper(self, f)
        self.__wrapped_by_plum__ = method

    def __call__(self, *args: Any, **kw: Any) -> Any:
        return _convert(self._method(*args, **kw), self._return_type)


def _classes_are_types(values: tuple[object, ...], /) -> bool:
    """Check whether `v.__class__ is type(v)` for all values `v`.

    This is a loop rather than `all` over a generator, because it runs on every call
    that uses the might-match cache, and the generator would take most of the time.

    Args:
        values (tuple[object, ...]): Values.

    Returns:
        bool: Whether the class of every value is its type.
    """
    for v in values:  # noqa: SIM110
        if v.__class__ is not type(v):
            return False
    return True


def _convert_async(
    method: Callable[..., Any], return_type: TypeHint, /
) -> tuple[Callable[..., Any], TypeHint]:
    """Prepare a method whose return value is converted to `return_type`.

    An `async def` method returns a coroutine, so its awaited result must be converted
    instead. The wrapper does that, so the returned type becomes `Any`. Unwrap first,
    since an invoked method can wrap an `async def` too.

    Args:
        method (function): Method.
        return_type (type): Return type of `method`.

    Returns:
        tuple[function, type]: Method and the type to convert its return value to.
    """
    if return_type is not Any and inspect.iscoroutinefunction(
        _unwrap_invoked_methods(method)
    ):
        return _async_return_conversion(method, return_type, _convert), Any
    return method, return_type


_MightMatchEntry = tuple[
    Callable[[tuple[object, ...]], bool], Callable[..., Any], TypeHint
]
"""A method of a might-match bucket, prepared for matching: a matcher bound to the
arity of the bucket, and the method and return type as `_convert_async` gives them."""

_MightMatchBucket = tuple[tuple[_MightMatchEntry, ...], bool]
"""A might-match bucket: the entries of the methods that are left, and whether the
first entry that matches settles the call. See `_might_match_bucket`."""


def _might_match_bucket(methods: MethodList, n: int, /) -> _MightMatchBucket:
    """Build the might-match bucket for the methods that are left for `n` arguments.

    If the methods have a resolution order, the entries are in that order, and the
    first that matches is what full resolution selects. Otherwise, they are in
    registration order, and only a unique match settles the call.

    Args:
        methods (:class:`.method.MethodList`): Methods that are left.
        n (int): Number of arguments.

    Returns:
        :obj:`_MightMatchBucket`: The bucket.
    """
    order = resolution_order(methods)
    entries = tuple(
        (_matcher(m.signature, n), *_convert_async(m.implementation, m.return_type))
        for m in (methods if order is None else order)
    )
    return entries, order is not None


class _DocDescriptor:
    """Serve `__doc__`: `_class_doc` on class access, `_compute_doc()` on instances.

    Shared by `Function` and `_BoundFunction`.
    """

    def __get__(self, instance: Any, owner: type) -> str | None:
        if instance is None:
            return getattr(owner, "_class_doc", None)
        doc: str | None = instance._compute_doc()
        return doc


@mypyc_attr(native_class=False)
class _ModuleDescriptor(str):
    """Serve `__module__` as the wrapped function's module on instance access.

    Shared by `Function` and `_BoundFunction`.

    A `str` subclass because CPython returns a class-level `__module__` verbatim
    without calling `__get__`, so the value itself must be a valid module string for
    tools like Sphinx; instance access does call `__get__`. (A `str` subclass is
    non-native, but `__module__` access is not on the hot path.)
    """

    __slots__ = ()

    def __get__(self, instance: Any, owner: type) -> str:
        module: str = instance._f.__module__
        return module


def _reconstruct_function(
    f: Callable[..., Any],
    owner: str | None,
    warn_redefinition: bool,
    registrations: list[tuple[Callable[..., Any], Signature | None, int | None]],
    /,
) -> "Function":
    """Rebuild a :class:`Function` from its pickled state.

    Args:
        f (function): Function that is wrapped.
        owner (str or None): Name of the class that owns the function.
        warn_redefinition (bool): Throw a warning whenever a method is redefined.
        registrations (list[tuple]): Registered methods as `(f, signature,
            precedence)` triples.

    Returns:
        :class:`Function`: Rebuilt function.
    """
    # Go through the constructor: a `mypyc`-compiled `Function` is a native class,
    # whose attributes must be initialised by `__init__`.
    function = Function(f, owner=owner, warn_redefinition=warn_redefinition)
    function._pending = registrations
    return function


@mypyc_attr(native_class=False)
class _Handle:
    """A weak-referenceable stand-in for a :class:`Function`. See
    :class:`_LiveFunctions` for why the indirection exists; non-native so that its
    deallocator is CPython's own and weak-reference callbacks actually fire.

    Slotted because there is one of these per live function and its whole purpose is
    to not waste memory: an instance is 56 bytes against 344 with a `__dict__`.
    `__weakref__` has to be listed explicitly -- a slotted class without it cannot be
    the target of a weak reference, which is the one thing this class exists for.
    """

    __slots__ = ("__weakref__", "function")

    def __init__(self, function: "Function", /) -> None:
        self.function = function


class _LiveFunctions:
    """The set of live :class:`Function`s, held without pinning any of them.

    A plain `WeakSet` of functions is not available here, and the reason is narrower
    than "a native class cannot be weakly referenced": since `NativeBase` it can, and
    `weakref.ref(f)` even reads as cleared once `f` dies. What the compiled
    deallocator omits is the `PyObject_ClearWeakRefs()` call, so the weak reference's
    callback never runs. A `WeakSet` is built on that callback, so its entry is never
    removed: it goes stale rather than disappearing, `len` keeps counting it while
    iteration yields nothing, and the dangling reference segfaults the interpreter at
    shutdown. That is mypyc/mypyc#1102 -- specifically the second of the two problems
    Jukka separates there, "native subclasses of non-native classes can trigger
    segfaults when using weakrefs"; python/mypy#19056 is the open fix. Measured on a
    `mypyc` wheel built from this branch, with `_Handle` removed::

        ref() is None   : True     <- looks fine
        callback fired  : False    <- but nothing is notified
        len(WeakSet)    : 1        <- so the entry is never dropped
        list(WeakSet)   : []
        exit status     : 139      <- and teardown crashes

    Each function is therefore reached through a plain-Python handle, whose
    deallocator is CPython's own: this set holds the handle weakly, the handle holds
    the function, and the function holds the handle back. That cycle keeps the entry
    alive for exactly as long as the function is reachable from anywhere else, and
    the cyclic garbage collector drops the pair once it is not, which is all
    :func:`plum.clear_all_cache` needs and leaves nothing pinned for the lifetime of
    the process.
    """

    _handles: "weakref.WeakSet[_Handle]"

    def __init__(self) -> None:
        self._handles = weakref.WeakSet()

    def add(self, f: "Function", /) -> None:
        f._handle = _Handle(f)
        self._handles.add(f._handle)

    def discard(self, f: "Function", /) -> None:
        # ponytail: the only call site today is test cleanup, never concurrent with
        # `__iter__`'s own `list(...)` snapshot. A production call site sharing that
        # exposure would need the same lock `clear_cache` uses around it.
        self._handles.discard(f._handle)

    def __iter__(self) -> "Iterator[Function]":
        # The `list` snapshots the `WeakSet`, which must not be mutated while it is
        # iterated -- resolving a registration can create or drop functions. Every
        # `Function` is still strongly reachable through `h.function` for the length
        # of the loop; the weak set is about not pinning them *between* loops.
        return (h.function for h in list(self._handles))

    def __contains__(self, f: object) -> bool:
        return any(h.function is f for h in self._handles)

    def __len__(self) -> int:
        return len(self._handles)


class Function(NativeBase):
    #: The class-level docstring, served as `Function.__doc__` by `_DocDescriptor`.
    _class_doc: ClassVar[str] = """A function.

    Args:
        f (function): Function that is wrapped.
        owner (str, optional): Name of the class that owns the function.
        warn_redefinition (bool, optional): Throw a warning whenever a method is
            redefined. Defaults to `False`.
    """

    _instances: ClassVar[_LiveFunctions] = _LiveFunctions()
    """Every live :class:`Function`, for :func:`plum.clear_all_cache`. Weak, so
    that a function that has gone out of scope is collected rather than pinned
    here for the lifetime of the process."""

    # Instance attributes are declared so `Function` can be a `mypyc` native class.
    _f: Callable[..., Any]
    _cache: dict[tuple[TypeHint, ...], tuple[Callable[..., Any], TypeHint]]
    _might_match_cache: dict[tuple[object, ...], _MightMatchBucket] | None
    _doc: str
    _owner_name: str | None
    _owner: type | None
    _warn_redefinition: bool
    _pending: list[tuple[Callable[..., Any], Signature | None, int | None]]
    _resolved: list[tuple[Callable[..., Any], Signature | None, int | None]]
    _resolver: Resolver
    _lock: threading.RLock
    _handle: _Handle
    __name__: str
    __qualname__: str
    __wrapped__: Callable[..., Any]

    def __init__(
        self,
        f: Callable[..., Any],
        /,
        owner: str | None = None,
        warn_redefinition: bool = False,
    ) -> None:
        Function._instances.add(self)

        self._f = f
        # Cache maps argument keys to `(method, return_type)`. Keys come either from
        # `__call__`, where each element is `self._resolver.cache_key(arg)`, or from
        # `invoke`, where each element is a `TypeHint`.
        self._cache = {}
        # For an uncacheable resolver, the methods that are not ruled out for arguments
        # with given cache keys. See `_resolve_miss`. `None` while the resolver is
        # cacheable, since such a function never uses it.
        self._might_match_cache = None

        # Guards the lazy resolution of pending registrations, which mutates each
        # registered function's `__annotations__` in place (via beartype's
        # `resolve_pep563`) and is otherwise not thread-safe. Reentrant because
        # `_resolve_pending_registrations` calls `clear_cache`, which also acquires this
        # lock. See GitHub issue #274.
        self._lock = threading.RLock()

        # `__doc__` is the `_DocDescriptor`, so store the raw docstring in `self._doc`.
        update_wrapper_names(self, f)
        self._doc = f.__doc__ if f.__doc__ else ""

        # `owner` is the name of the owner. We will later attempt to resolve to
        # which class it actually points.
        self._owner_name = owner
        self._owner = None

        self._warn_redefinition = warn_redefinition

        # Initialise pending and resolved methods.
        self._pending = []
        self._resolver = Resolver(
            self.__name__,
            warn_redefinition=self._warn_redefinition,
        )
        self._resolved = []

    def __reduce__(self) -> tuple[Callable[..., Any], tuple[Any, ...]]:
        # `_pending` and `_resolved` are swapped in several steps under `self._lock`
        # (see `clear_cache`), so snapshot them under it too. The lock and the cache are
        # not pickled: the constructor makes fresh ones.
        with self._lock:
            registrations = self._resolved + self._pending
        args = (self._f, self._owner_name, self._warn_redefinition, registrations)
        return _reconstruct_function, args

    @property
    def owner(self) -> type | None:
        """object or None: Owner of the function. If `None`, then there is no owner."""
        if self._owner is None and self._owner_name is not None:
            name = self._owner_name.split(".")[-1]
            self._owner = self._f.__globals__[name]
            # Check if the ownership needs to be transferred to another class. This
            # can be very important for preventing infinite loops.
            while self._owner in _owner_transfer:
                self._owner = _owner_transfer[self._owner]
        return self._owner

    def _compute_doc(self) -> str | None:
        """Compute the function's documentation.

        This is the documentation given at initialisation, with the documentation of
        all other registered methods appended.
        """
        try:
            self._resolve_pending_registrations()
        except NameError:
            # When `staticmethod` is combined with `from __future__ import
            # annotations`, in Python 3.10 and higher `staticmethod` will
            # attempt to inherit `__doc__` (see
            # https://docs.python.org/3/library/functions.html#staticmethod).
            # Since we are still in class construction, forward references are
            # not yet defined, so attempting to resolve all pending methods
            # might fail with a `NameError`. This is fine, because later calling
            # `__doc__` on the `staticmethod` will again call this `__doc__`, at
            # which point all methods will resolve properly. For now, we just
            # ignore the error and undo the partially completed
            # :meth:`Function._resolve_pending_registrations` by clearing the
            # cache.
            self.clear_cache(reregister=False)

        # Don't do any fancy appending of docstrings when the environment variable
        # `PLUM_SIMPLE_DOC` is set to `1`.
        if "PLUM_SIMPLE_DOC" in os.environ and os.environ["PLUM_SIMPLE_DOC"] == "1":
            return self._doc

        # Derive the basis of the docstring from `self._f`, removing any indentation.
        doc = self._doc.strip()
        if doc:
            # Do not include the first line when removing the indentation.
            lines = doc.splitlines()
            doc = lines[0]
            # There might not be more than one line.
            if len(lines) > 1:
                doc += "\n" + textwrap.dedent("\n".join(lines[1:]))

        # Append the docstrings of all other implementations to it. Exclude the
        # docstring from `self._f`, because that one forms the basis (see boave).
        resolver_doc = self._resolver.doc(exclude=self._f)
        if resolver_doc:
            # Add a newline if the documentation is non-empty.
            if doc:
                doc = doc + "\n\n"
            doc += resolver_doc
            # Replace separators with horizontal lines of the right length.
            separator_length = max(map(len, doc.splitlines()))
            doc = doc.replace("<separator>", "-" * separator_length)

        # If the docstring is empty, return `None`, which is consistent with omitting
        # the docstring.
        return doc if doc else None

    @property
    def methods(self) -> MethodList:
        """list[:class:`.method.Method`]: All available methods."""
        self._resolve_pending_registrations()
        return self._resolver.methods

    def dispatch(
        self: Self, method: Callable[..., Any] | None = None, precedence: int = 0
    ) -> Self | Callable[[Callable[..., Any]], Self]:
        """Decorator to extend the function with another signature.

        Args:
            precedence (int, optional): Precedence of the signature. Defaults to `0`.

        Returns:
            function: Decorator.
        """
        if method is None:
            return lambda m: self.dispatch(m, precedence=precedence)  # type: ignore[return-value]

        self.register(method, precedence=precedence)
        return self

    def dispatch_multi(
        self: Self, *signatures: Signature | tuple[TypeHint, ...]
    ) -> Callable[[Callable[..., Any]], Self]:
        """Decorator to extend the function with multiple signatures at once.

        Args:
            *signatures (tuple or :class:`.signature.Signature`): Signatures to
                register.

        Returns:
            function: Decorator.
        """
        resolved_signatures = []
        for signature in signatures:
            if isinstance(signature, Signature):
                resolved_signatures.append(signature)
            elif isinstance(signature, tuple):
                resolved_signatures.append(Signature(*signature))
            else:
                # `TypeError` (not `ValueError`) to match the compiled build, where the
                # typed vararg rejects bad input at the C boundary before this runs.
                raise TypeError(
                    f"Signature `{signature}` must be a tuple or of type "
                    f"`plum.signature.Signature`."
                )

        def decorator(method: Callable[..., Any], /) -> "Function":
            # The precedence will not be used, so we can safely set it to `None`.
            for signature in resolved_signatures:
                self.register(method, signature=signature, precedence=None)
            return self

        return decorator  # type: ignore[return-value]

    def clear_cache(self, reregister: bool = True) -> None:
        """Clear cache.

        Args:
            reregister (bool, optional): Also reregister all methods. Defaults to
                `True`.
        """
        # Serialise against concurrent resolution: the `reregister` branch swaps
        # `_pending`/`_resolved`/`_resolver` in multiple steps. See GitHub issue #274.
        with self._lock:
            # Replace the dictionary rather than emptying it in place: a call that is
            # still resolving a method must not store its result in the live cache. See
            # `_resolve_miss` for why.
            self._cache = {}
            # Make a new dictionary rather than one on first use in `_resolve_miss`: a
            # call that computed its key before this point must not be able to make its
            # dictionary the live one. See `_resolve_miss`.
            self._might_match_cache = None if self._resolver.is_cacheable else {}

            if reregister:
                # Add all resolved to pending.
                self._pending.extend(self._resolved)

                # Clear resolved.
                self._resolved = []
                self._resolver = Resolver(
                    self._resolver.function_name,
                    warn_redefinition=self._warn_redefinition,
                )

    def register(
        self,
        f: Callable[..., Any],
        signature: Signature | None = None,
        precedence: int | None = 0,
    ) -> None:
        """Register a method.

        Either `signature` or `precedence` must be given.

        Args:
            f (function): Function that implements the method.
            signature (:class:`.signature.Signature`, optional): Signature. If it is
                not given, it will be derived from `f`.
            precedence (int, optional): Precedence of the function. If `signature` is
                given, then this argument will not be used. Defaults to `0`.
        """
        # Serialise against concurrent resolution, which iterates over `_pending` and
        # then replaces it: an append in between would go into the discarded list.
        with self._lock:
            self._pending.append((f, signature, precedence))

    def _resolve_pending_registrations(self) -> None:
        # Fast path: nothing pending. This unlocked check keeps the common
        # already-resolved case, which is the hot dispatch path, lock-free.
        if not self._pending:
            return

        # Resolution mutates each registered function's annotations in place and is not
        # thread-safe, so serialise it. See GitHub issue #274.
        with self._lock:
            # Re-check under the lock: another thread may have completed the resolution
            # while we were waiting to acquire it.
            if not self._pending:
                return

            # Keep track of whether anything registered.
            registered = False

            # Perform any pending registrations.
            for f, signature, precedence in self._pending:
                # Add to resolved registrations.
                self._resolved.append((f, signature, precedence))

                # Obtain the signature if it is not available.
                if signature is None:
                    # When signature is `None`, precedence should always be set.
                    assert precedence is not None
                    signature = Signature.from_callable(f, precedence=precedence)
                else:
                    # Ensure that the implementation is `f`, but make a copy before
                    # mutating.
                    signature = copy(signature)

                # Process default values.
                for subsignature in append_default_args(signature, f):
                    submethod = Method(f, subsignature, function_name=self.__name__)
                    self._resolver.register(submethod)
                    registered = True

            if registered:
                self._pending = []

                # Clear cache. Reenters `self._lock`, which is why it is an `RLock`.
                self.clear_cache(reregister=False)

    def resolve_method(
        self, target: tuple[object, ...] | Signature
    ) -> tuple[Callable[..., Any], TypeHint]:
        """Find the method and return type for arguments.

        Args:
            target (object): Target.

        Returns:
            `tuple[function, type]`:
                * Method.
                * Return type.
        """
        self._resolve_pending_registrations()

        try:
            # Attempt to find the method using the resolver.
            method = self._resolver.resolve(target)
            impl = method.implementation
            return_type = method.return_type

        # The two `except` clauses use distinct variable names (`e_ambiguous` /
        # `e_not_found`) rather than a shared `e`: `mypyc` gives a reused exception
        # variable a single type, so binding the second exception type to it fails a
        # runtime type check.
        except AmbiguousLookupError as e_ambiguous:
            __tracebackhide__ = True

            # Change the function name if this is a method.
            if self.owner:
                e_ambiguous.f_name = self.__qualname__
            raise e_ambiguous from None

        except NotFoundLookupError as e_not_found:
            __tracebackhide__ = True

            # Change the function name if this is a method.
            if self.owner:
                e_not_found.f_name = self.__qualname__
            impl, return_type = self._handle_not_found_lookup_error(e_not_found)

        return impl, return_type

    def _handle_not_found_lookup_error(
        self, ex: NotFoundLookupError, /
    ) -> tuple[Callable[..., Any], TypeHint]:
        if not self.owner:
            # Not in a class. Nothing we can do.
            raise ex from None

        # In a class. Walk through the classes in the class's MRO, except for this
        # class, and try to get the method.
        method: Callable[..., Any] | None = None
        return_type: TypeHint = object

        for c in self.owner.__mro__[1:]:
            # Skip the top of the type hierarchy given by `object` and `type`. We do
            # not suddenly want to fall back to any unexpected default behaviour.
            if c in {object, type}:
                continue

            # We need to check `c.__dict__` here instead of using `hasattr` since e.g.
            # `c.__le__` will return  even if `c` does not implement `__le__`!
            if self._f.__name__ in c.__dict__:
                method = getattr(c, self._f.__name__)
            else:
                # For some reason, coverage fails to catch the `continue` below. Add
                # the do-nothing `_ = None` fixes this.
                # TODO: Remove this once coverage properly catches this.
                _ = None
                continue

            # Ignore abstract methods.
            if getattr(method, "__isabstractmethod__", False):
                method = None
                continue

            # We found a good candidate. Break.
            break

        if not method:
            # If no method has been found after walking through the MRO, raise the
            # original exception.
            raise ex from None
        return method, return_type

    def __call__(self, *args: object, **kw: object) -> object:
        __tracebackhide__ = True
        # Resolve pending registrations before the lookup, since `register` leaves
        # outdated entries in the cache until then.
        if self._pending:
            self._resolve_pending_registrations()
        # Take the cache before computing the key. `cache_key` changes before the cache
        # is replaced, so a key from an outdated `cache_key` can only end up in an old
        # dictionary, which nothing reads any more.
        cache = self._cache
        key = tuple(map(self._resolver.cache_key, args))
        try:
            method, return_type = cache[key]
        except KeyError:
            method, return_type = self._resolve_miss(args, key, cache)
        return _convert(method(*args, **kw), return_type)

    def _resolve_method_for_types(
        self, types: tuple[TypeHint, ...]
    ) -> tuple[Callable[..., Any], TypeHint]:
        """Find the method and return type for types, using the cache."""
        # Before attempting to use the cache, resolve any unresolved registrations. Use
        # an `if`-statement to speed up the common case.
        if self._pending:
            self._resolve_pending_registrations()

        cache = self._cache
        try:
            return cache[types]
        except KeyError:
            __tracebackhide__ = True
            signature = Signature(*(resolve_type_hint(t) for t in types))
            return self._resolve_miss(signature, types, cache)

    def _resolve_miss(
        self,
        target: tuple[object, ...] | Signature,
        key: tuple[object, ...],
        cache: dict[tuple[object, ...], tuple[Callable[..., Any], TypeHint]],
        /,
    ) -> tuple[Callable[..., Any], TypeHint]:
        """Resolve `target` after `key` missed the method cache `cache`.

        If the resolver is uncacheable, the methods that cannot match arguments with
        this key are ruled out. If the methods that are left are all cacheable, the
        method itself is cached, as for a cacheable resolver. Otherwise, a bucket of
        the methods that are left is cached under `key` in the might-match cache. If
        they are in resolution order, the first that matches is selected. Otherwise, a
        unique match is selected. In any other case, `target` is resolved over all
        methods, which also takes into account registrations made since the bucket was
        built. A `Signature` from `invoke` has no values to rule methods out with, so it
        is resolved over all methods.

        Args:
            target (tuple or :class:`.signature.Signature`): Arguments, or a signature
                from `invoke`.
            key (tuple): Key that missed the method cache.
            cache (dict): Method cache that `key` missed.

        Returns:
            tuple[function, type]: Method and return type.
        """
        __tracebackhide__ = True
        resolver = self._resolver
        cacheable = resolver.is_cacheable
        bucket: _MightMatchBucket | None = None
        might_match_cache = self._might_match_cache
        if (
            not cacheable
            and isinstance(target, tuple)
            and might_match_cache is not None
            # `key` was computed before `cache` was taken. If `cache` is still the live
            # method cache, then `clear_cache` has not run since, so `key`,
            # `resolver` and `might_match_cache` belong together.
            and cache is self._cache
            # The cache key uses `type(v)`, but matching uses `v.__class__`, which a
            # value can fake. Values that do are resolved over all methods.
            and _classes_are_types(target)
        ):
            try:
                bucket = might_match_cache[key]
            except KeyError:
                # Rule out the methods whose cacheable generalisation does not match.
                # Those match at least the values that the methods match, and whether
                # they match depends only on `key`, so the same methods are ruled out
                # for every argument with this key.
                methods = MethodList(
                    m
                    for m in resolver.methods
                    if m.signature.cacheable_generalisation.match(target)
                )
                # If the methods that are left are all cacheable, then `key` decides
                # which of them match, so the method itself can be cached.
                cacheable = all(m.signature.is_cacheable for m in methods)
                if not cacheable:
                    bucket = _might_match_bucket(methods, len(target))
                    if len(might_match_cache) >= _MIGHT_MATCH_CACHE_LIMIT:
                        might_match_cache.clear()
                    might_match_cache[key] = bucket
            if bucket is not None:
                # The entries hold methods that are already converted for `async def`,
                # so they can be returned as they are.
                entries, first_wins = bucket
                if first_wins:
                    # The first method that matches is the one that full resolution
                    # selects. See `resolution_order`.
                    for match, impl, return_type in entries:
                        if match(target):
                            return impl, return_type
                else:
                    # A method that matches alone is the only candidate that
                    # `Resolver.resolve` can collect, so full resolution selects it.
                    hits = [entry for entry in entries if entry[0](target)]
                    if len(hits) == 1:
                        return hits[0][1], hits[0][2]

        # If `clear_cache` runs while the method is being resolved, the result may be
        # outdated and must not end up in the cache. Holding `self._lock` during
        # resolution would prevent this. However, resolution can run user code, e.g. a
        # custom `__instancecheck__`, and the lock would then block `clear_cache` and
        # every other call that misses the cache for as long as that code runs. Instead,
        # `clear_cache` replaces `self._cache` with a new dictionary, and the caller
        # takes `self._cache` before computing the key: afterwards, `cache` is either
        # still the live cache, or the old dictionary, which nothing reads any more, so
        # storing into it is harmless.
        # Resolve over all methods, not over those of a bucket, which may predate a
        # registration.
        method, return_type = _convert_async(*self.resolve_method(target))

        if cacheable:
            # Empty a full cache rather than stop caching, so that arguments that are
            # first seen later are still cached.
            if resolver.literals and len(cache) >= _LITERAL_CACHE_LIMIT:
                cache.clear()
            cache[key] = method, return_type
        return method, return_type

    def invoke(self, *types: TypeHint) -> Callable[..., Any]:
        """Invoke a particular method.

        Args:
            *types: Types to resolve.

        Returns:
            function: Method.
        """
        method, return_type = self._resolve_method_for_types(types)
        return _InvokedMethod(self._f, method, return_type)

    @overload
    def __get__(self, instance: None, owner: type, /) -> "Function": ...
    @overload
    def __get__(self, instance: object, owner: type, /) -> MethodType: ...

    def __get__(
        self, instance: object | None, owner: type, /
    ) -> "Function | MethodType":
        if instance is None:
            return self
        return MethodType(_BoundFunction(self, instance), instance)

    def __repr__(self) -> str:
        return (
            f"<multiple-dispatch function {self.__qualname__} (with"
            f" {len(self._resolver)} registered and {len(self._pending)}"
            f" pending method(s))>"
        )


# Attach `__doc__`/`__module__` here, not in the class body: `mypyc` replaces a class
# `__doc__` with a filler. These descriptors serve instance access (`f.__doc__`,
# `f.__module__`). `setattr` also stops `mypy` treating these as class variables.
setattr(Function, "__doc__", _DocDescriptor())  # noqa: B010
setattr(Function, "__module__", _ModuleDescriptor(__name__))  # noqa: B010


class _DispatchFunction(Protocol):
    """Protocol for the `dispatch` method of a function."""

    def __call__(
        self, method: Callable[..., Any] | None, precedence: int
    ) -> Self | Callable[[Callable[..., Any]], Self]: ...


class _BoundFunctionProto(Protocol):
    """Subset of :class:`Function`'s interface required by :class:`_BoundFunction`.

    Declaring `_BoundFunction._f` with this Protocol rather than :class:`Function`
    directly prevents `mypy` from applying `Function.__get__`'s descriptor protocol
    when resolving instance-attribute accesses of `_f`.
    """

    _f: Callable[..., Any]

    def __call__(self, *args: object, **kw: object) -> object: ...

    def invoke(self, *types: TypeHint) -> Callable[..., Any]: ...

    @property
    def methods(self) -> MethodList: ...

    def dispatch(
        self,
        method: Callable[..., Any] | None = None,
        precedence: int = 0,
    ) -> Any: ...


class _BoundFunction(NativeBase):
    #: The class-level docstring, served as `_BoundFunction.__doc__` by
    #: `_DocDescriptor`.
    _class_doc: ClassVar[str] = """A bound instance of `.function.Function`.

    Args:
        f (:class:`.function.Function`): Bound function.
        instance (object): Instance to which the function is bound.
    """

    # Declared so `_BoundFunction` is a `mypyc` native class (like `Function`), which
    # speeds up bound (class-method) dispatch. `_f` holds a `Function` (typed as proto);
    # the dunders are also what `update_wrapper_names` writes.
    _f: _BoundFunctionProto
    _instance: object
    __name__: str
    __qualname__: str
    __wrapped__: Callable[..., Any]

    def __init__(self, f: "Function", instance: object) -> None:
        self._f = f
        self._instance = instance
        # Wrap the underlying function `f._f`, like `Function`. `__doc__`/`__module__`
        # are served by the descriptors attached below.
        update_wrapper_names(self, f._f)

    def _compute_doc(self) -> str | None:
        return self._f.__doc__

    def __call__(self, _: object, *args: object, **kw: object) -> object:
        return self._f(self._instance, *args, **kw)

    def invoke(self, *types: TypeHint) -> Callable[..., Any]:
        """See :meth:`.Function.invoke`."""
        # Unlike `Function.invoke`, `_BoundInvokedMethod` sets no `__wrapped_by_plum__`:
        # it prepends `self._instance`, so there is no extendable method to unwrap to.
        return _BoundInvokedMethod(self, types)

    @property
    def methods(self) -> MethodList:
        """list[:class:`.method.Method`]: All available methods."""
        return self._f.methods

    @property
    def dispatch(self) -> _DispatchFunction:
        """See :meth:`.Function.dispatch`."""
        return self._f.dispatch


# See `Function` above: the descriptors serve `__doc__`/`__module__` on instances.
setattr(_BoundFunction, "__doc__", _DocDescriptor())  # noqa: B010
setattr(_BoundFunction, "__module__", _ModuleDescriptor(__name__))  # noqa: B010


class _BoundInvokedMethod(NativeBase):
    """Callable returned by :meth:`_BoundFunction.invoke` (see there)."""

    def __init__(self, bound: "_BoundFunction", types: tuple[TypeHint, ...]) -> None:
        self._bound = bound
        self._types = types
        # `bound.__wrapped__` is the underlying function (`f._f`), set in
        # `_BoundFunction.__init__`.
        update_wrapper(self, bound.__wrapped__)

    def __call__(self, *args: Any, **kw: Any) -> Any:
        # TODO: Can we do this without `type` here?
        method = self._bound._f.invoke(type(self._bound._instance), *self._types)
        return method(self._bound._instance, *args, **kw)

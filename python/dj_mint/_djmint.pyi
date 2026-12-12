from typing import Any

class ParsedModelSpec:
    """A ModelSpec tuple already parsed and column-validated; accepted anywhere
    hydrate_tree()/fetch_hydrate() take a spec, skipping the per-call parse."""

    @property
    def attnames(self) -> tuple[str, ...]: ...

class ParsedPlan:
    """ops + helpers parsed once; accepted wherever `ops` is, with `helpers` then ignored."""

    def __len__(self) -> int: ...

def parse_plan(ops: list[int], helpers: list[Any]) -> ParsedPlan: ...
def parse_spec(root_spec: tuple, ncols: int) -> ParsedModelSpec: ...
def hydrate(
    model: type,
    attnames: list[str],
    rows: list[tuple],
    state_cls: type,
    state_proto: dict,
) -> list[Any]: ...
def hydrate_tree(
    root_spec: tuple | ParsedModelSpec,
    rows: list[tuple],
    ops: list[int] | ParsedPlan,
    helpers: list[Any],
) -> list[Any]: ...
def convert_rows(
    kind: int,
    keys: list[str],
    rows: list[tuple],
    ops: list[int] | ParsedPlan,
    helpers: list[Any],
) -> list[Any]: ...
def serialize_tree(
    root_spec: tuple,
    rows: list[tuple],
    ops: list[int] | ParsedPlan,
    helpers: list[Any],
) -> list[Any]: ...
def fetch_hydrate(
    root_spec: tuple | ParsedModelSpec,
    ops: list[int] | ParsedPlan,
    helpers: list[Any],
    fetch: tuple,
) -> list[Any]: ...
def fetch_convert(
    kind: int,
    keys: list[str],
    ops: list[int] | ParsedPlan,
    helpers: list[Any],
    fetch: tuple,
) -> list[Any]: ...
def fetch_serialize(
    root_spec: tuple,
    ops: list[int] | ParsedPlan,
    helpers: list[Any],
    fetch: tuple,
) -> list[Any]: ...
def hydrate_iter(
    fetch: tuple,
    root_spec: tuple | ParsedModelSpec,
    ops: list[int] | ParsedPlan,
    helpers: list[Any],
) -> Any: ...  # lazy iterator: fetchmany chunks pulled per __next__
def convert_iter(
    fetch: tuple,
    kind: int,
    keys: list[str],
    ops: list[int] | ParsedPlan,
    helpers: list[Any],
) -> Any: ...
def serialize_iter(
    fetch: tuple,
    root_spec: tuple,
    ops: list[int] | ParsedPlan,
    helpers: list[Any],
) -> Any: ...
def flat_key(
    compiler: Any,
    qs: Any,
    col_type: type,
    generation: int,
) -> tuple: ...  # (model, fetch_mode, column signature, annotation items, generation)

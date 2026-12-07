from typing import Any

def hydrate(
    model: type,
    attnames: list[str],
    rows: list[tuple],
    state_cls: type,
    state_proto: dict,
) -> list[Any]: ...
def convert_hydrate(
    model: type,
    attnames: list[str],
    rows: list[tuple],
    state_cls: type,
    state_proto: dict,
    ops: list[int],
    helpers: list[Any],
) -> list[Any]: ...
def hydrate_tree(
    root_spec: tuple,
    rows: list[tuple],
    ops: list[int],
    helpers: list[Any],
) -> list[Any]: ...
def convert_rows(
    kind: int,
    keys: list[str],
    rows: list[tuple],
    ops: list[int],
    helpers: list[Any],
) -> list[Any]: ...
def serialize_tree(
    root_spec: tuple,
    rows: list[tuple],
    ops: list[int],
    helpers: list[Any],
) -> list[Any]: ...

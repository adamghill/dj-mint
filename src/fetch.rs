//! Fetch: the cursor_iter() loop in Rust, feeding the builders directly so
//! rows never pass through a Python generator.

use pyo3::prelude::*;
use pyo3::types::{PyList, PyString, PyTuple};

use crate::convert::PlanArg;
use crate::emit::{check_kind_width, Ctx, RowKind};
use crate::ffi::{intern_all, row_tuple};
use crate::spec::{spec_node, RawSerNode, SerNode};

// ---------------------------------------------------------------------------
// Fetch: the cursor_iter() loop in Rust, feeding the builders directly so rows
// never pass through a Python generator.
// ---------------------------------------------------------------------------

/// The cursor side of a fetch call: `(cursor, chunk_size, sentinel, col_count)`,
/// matching execute_compiled()'s arguments.
pub(crate) struct Fetch<'py> {
    pub(crate) cursor: Bound<'py, PyAny>,
    pub(crate) chunk_size: usize,
    pub(crate) sentinel: Bound<'py, PyAny>,
    pub(crate) col_count: Option<usize>,
}

impl<'py> FromPyObject<'_, 'py> for Fetch<'py> {
    type Error = PyErr;

    fn extract(ob: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        let (cursor, chunk_size, sentinel, col_count) = ob.extract()?;
        Ok(Fetch {
            cursor,
            chunk_size,
            sentinel,
            col_count,
        })
    }
}

/// `iter(lambda: cursor.fetchmany(chunk_size), sentinel)` per row, with the
/// `[:col_count]` truncation and `finally: cursor.close()` cursor_iter() does.
/// On error the close error replaces it, matching Python's try/finally.
///
/// `trim: false` skips the truncation for an emitter that only reads columns below `col_count`
/// by index (the model builders): the slice would be a copy per row for nothing.
/// `whole_chunk` may take a whole fetched chunk instead of row by row; it returns false to
/// leave that chunk to `emit`.
pub(crate) fn fetch_rows<'py>(
    fetch: &Fetch<'py>,
    trim: bool,
    mut whole_chunk: impl FnMut(&Bound<'py, PyAny>) -> PyResult<bool>,
    mut emit: impl FnMut(Bound<'py, PyAny>) -> PyResult<()>,
) -> PyResult<()> {
    let cursor = &fetch.cursor;
    let col_count = if trim { fetch.col_count } else { None };
    let mut run = || -> PyResult<()> {
        loop {
            let rows = cursor.call_method1("fetchmany", (fetch.chunk_size,))?;
            if rows.eq(&fetch.sentinel)? {
                return Ok(());
            }
            if col_count.is_none() && whole_chunk(&rows)? {
                continue;
            }
            for row in rows.try_iter()? {
                let row = row?;
                let row = match col_count {
                    Some(n) => {
                        row.get_item(pyo3::types::PySlice::new(row.py(), 0, n as isize, 1))?
                    }
                    None => row,
                };
                emit(row)?;
            }
        }
    };
    let result = run();
    let close = cursor.call_method0("close").map(drop);
    match (result, close) {
        (Ok(()), Ok(())) => Ok(()),
        (Ok(()), Err(e)) | (Err(_), Err(e)) => Err(e),
        (Err(e), Ok(())) => Err(e),
    }
}

/// Never takes a chunk whole.
fn by_row(_: &Bound<'_, PyAny>) -> PyResult<bool> {
    Ok(false)
}

/// Appends a fetched chunk to `out` as is when it is a list of exact tuples at least `ncols`
/// wide: what an all-pass values_list() emits row by row (the row itself, see emit_row), so
/// one extend gives the same list. Anything else (list rows, short rows) goes row by row.
fn extend_whole<'py>(
    out: &Bound<'py, PyList>,
    rows: &Bound<'py, PyAny>,
    ncols: usize,
) -> PyResult<bool> {
    let Ok(rows) = rows.cast::<PyList>() else {
        return Ok(false);
    };
    let fits = rows
        .iter()
        .all(|r| r.cast_exact::<PyTuple>().is_ok_and(|t| t.len() >= ncols));
    if fits {
        out.call_method1(pyo3::intern!(out.py(), "extend"), (rows,))?;
    }
    Ok(fits)
}

/// fetch + hydrate for the non-chunked read path: mirrors execute_sql()'s
/// cursor_iter loop, hydrating each row as it's fetched.
#[pyfunction]
pub(crate) fn fetch_hydrate<'py>(
    py: Python<'py>,
    root_spec: Bound<'py, PyAny>,
    ops: &Bound<'py, PyAny>,
    helpers: &Bound<'py, PyList>,
    fetch: Fetch<'py>,
) -> PyResult<Bound<'py, PyList>> {
    let plan = PlanArg::from_py(ops, helpers)?;
    let ncols = plan.plan().ops.len();
    let ctx = Ctx::new(py, plan.plan());
    let root = spec_node(&root_spec, ncols)?;
    let out = PyList::empty(py);
    fetch_rows(&fetch, false, by_row, |row| {
        out.append(ctx.build_obj(root.node(), &row_tuple(row, ncols)?)?)
    })?;
    Ok(out)
}

/// fetch + convert_rows for the non-chunked read path.
#[pyfunction]
pub(crate) fn fetch_convert<'py>(
    py: Python<'py>,
    kind: u8,
    keys: Vec<Bound<'py, PyString>>,
    ops: &Bound<'py, PyAny>,
    helpers: &Bound<'py, PyList>,
    fetch: Fetch<'py>,
) -> PyResult<Bound<'py, PyList>> {
    let kind = RowKind::try_from(kind)?;
    let plan = PlanArg::from_py(ops, helpers)?;
    let ncols = plan.plan().ops.len();
    check_kind_width(&kind, keys.len(), ncols)?;
    let ctx = Ctx::new(py, plan.plan());
    let keys = match kind {
        RowKind::Dict => intern_all(&keys),
        _ => Vec::new(),
    };
    let out = PyList::empty(py);
    // All-pass tuple rows are emitted as fetched (emit_row): take whole chunks.
    let whole = matches!(kind, RowKind::Tuple) && plan.plan().all_pass;
    fetch_rows(
        &fetch,
        true,
        |rows| Ok(whole && extend_whole(&out, rows, ncols)?),
        |row| out.append(ctx.emit_row(&kind, &keys, &row_tuple(row, ncols)?)?),
    )?;
    Ok(out)
}
/// fetch + serialize_tree for the non-chunked read path.
#[pyfunction]
pub(crate) fn fetch_serialize<'py>(
    py: Python<'py>,
    root_spec: RawSerNode<'py>,
    ops: &Bound<'py, PyAny>,
    helpers: &Bound<'py, PyList>,
    fetch: Fetch<'py>,
) -> PyResult<Bound<'py, PyList>> {
    let plan = PlanArg::from_py(ops, helpers)?;
    let ncols = plan.plan().ops.len();
    let ctx = Ctx::new(py, plan.plan());
    let root = SerNode::parse(root_spec, ncols)?;
    let out = PyList::empty(py);
    fetch_rows(&fetch, true, by_row, |row| {
        out.append(ctx.emit_dict(&root, &row_tuple(row, ncols)?)?)
    })?;
    Ok(out)
}

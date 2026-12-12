//! Fetch: the cursor_iter() loop in Rust, feeding the builders directly so
//! rows never pass through a Python generator.

use pyo3::prelude::*;
use pyo3::types::{PyList, PyString};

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

impl<'py> FromPyObject<'py> for Fetch<'py> {
    fn extract_bound(ob: &Bound<'py, PyAny>) -> PyResult<Self> {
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
pub(crate) fn fetch_rows<'py>(
    fetch: &Fetch<'py>,
    mut emit: impl FnMut(Bound<'py, PyAny>) -> PyResult<()>,
) -> PyResult<()> {
    let cursor = &fetch.cursor;
    let run = |emit: &mut dyn FnMut(Bound<'py, PyAny>) -> PyResult<()>| -> PyResult<()> {
        loop {
            let rows = cursor.call_method1("fetchmany", (fetch.chunk_size,))?;
            if rows.eq(&fetch.sentinel)? {
                return Ok(());
            }
            for row in rows.try_iter()? {
                let row = row?;
                let row = match fetch.col_count {
                    Some(n) => {
                        row.get_item(pyo3::types::PySlice::new(row.py(), 0, n as isize, 1))?
                    }
                    None => row,
                };
                emit(row)?;
            }
        }
    };
    let result = run(&mut emit);
    let close = cursor.call_method0("close").map(drop);
    match (result, close) {
        (Ok(()), Ok(())) => Ok(()),
        (Ok(()), Err(e)) | (Err(_), Err(e)) => Err(e),
        (Err(e), Ok(())) => Err(e),
    }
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
    fetch_rows(&fetch, |row| {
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
    fetch_rows(&fetch, |row| {
        out.append(ctx.emit_row(&kind, &keys, &row_tuple(row, ncols)?)?)
    })?;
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
    fetch_rows(&fetch, |row| {
        out.append(ctx.emit_dict(&root, &row_tuple(row, ncols)?)?)
    })?;
    Ok(out)
}

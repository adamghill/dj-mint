//! The lazy version of fetch_*(): a cursor_iter()-equivalent iterator whose
//! __next__ pulls buffered fetchmany() chunks in Rust, so chunked reads
//! (iterator(), server-side cursors) keep stock's fetch timing, cursor
//! lifetime and per-chunk laziness without the Python generator stepping.

use pyo3::prelude::*;
use pyo3::types::{PyList, PyString};

use crate::convert::{ParsedPlan, PlanArg};
use crate::emit::{check_kind_width, Ctx, RowKind};
use crate::fetch::Fetch;
use crate::ffi::{intern_all, row_tuple};
use crate::spec::{ModelNode, ParsedModelSpec, RawSerNode, SerNode};

/// The lazy version of fetch_*(): a cursor_iter()-equivalent iterator whose
/// __next__ pulls buffered fetchmany() chunks in Rust, so chunked reads
/// (iterator(), server-side cursors) keep stock's fetch timing, cursor
/// lifetime and per-chunk laziness without the Python generator stepping.
///
/// The cursor is passed in already executed (inside the caller's generator,
/// so creation+execute still happen on the first next(), exactly like
/// execute_sql()). Each fetchmany() chunk is emitted into `buf` at refill
/// time; close-on-exhaust/error/drop mirrors cursor_iter()'s finally.
#[pyclass]
pub(crate) struct RowIter {
    cursor: Py<PyAny>,
    chunk_size: usize,
    sentinel: Py<PyAny>,
    col_count: Option<usize>,
    plan: Py<ParsedPlan>,
    emit: Emit,
    buf: std::collections::VecDeque<Py<PyAny>>,
    done: bool,
}

enum Emit {
    Hydrate(Py<ParsedModelSpec>),
    Convert {
        kind: RowKind,
        keys: Vec<Py<PyString>>,
    },
    Serialize(SerNode),
}

impl RowIter {
    /// `ops` is a ParsedPlan or a list of op ints; either way it is parsed at most once for the
    /// iterator's whole life (not once per fetchmany chunk).
    fn new<'py>(
        py: Python<'py>,
        fetch: Fetch<'py>,
        ops: &Bound<'py, PyAny>,
        helpers: &Bound<'py, PyList>,
        emit: Emit,
    ) -> PyResult<Self> {
        let plan = match PlanArg::from_py(ops, helpers)? {
            PlanArg::Parsed(p) => p.unbind(),
            PlanArg::Owned(p) => Py::new(py, p)?,
        };
        Ok(RowIter {
            cursor: fetch.cursor.unbind(),
            chunk_size: fetch.chunk_size,
            sentinel: fetch.sentinel.unbind(),
            col_count: fetch.col_count,
            plan,
            emit,
            buf: std::collections::VecDeque::new(),
            done: false,
        })
    }

    fn close_cursor(&self, py: Python<'_>) -> PyResult<()> {
        self.cursor.bind(py).call_method0("close").map(drop)
    }

    /// Pull the next fetchmany() chunk into `buf`; false when exhausted.
    /// `iter(lambda: fetchmany(n), sentinel)` per chunk, like cursor_iter().
    fn refill(&mut self, py: Python) -> PyResult<bool> {
        loop {
            let rows = self
                .cursor
                .bind(py)
                .call_method1("fetchmany", (self.chunk_size,))?;
            if rows.eq(self.sentinel.bind(py))? {
                self.close_cursor(py)?;
                self.done = true;
                return Ok(false);
            }
            let plan = &self.plan.get().plan;
            let ncols = plan.ops.len();
            let ctx = Ctx::new(py, plan);
            for row in rows.try_iter()? {
                let row = row?;
                let row = match self.col_count {
                    Some(n) => row.get_item(pyo3::types::PySlice::new(py, 0, n as isize, 1))?,
                    None => row,
                };
                let row = row_tuple(row, ncols)?;
                self.buf.push_back(
                    match &self.emit {
                        Emit::Hydrate(h) => ctx.build_obj(&h.bind(py).borrow().node, &row)?,
                        Emit::Convert { kind, keys } => ctx.emit_row(kind, keys, &row)?,
                        Emit::Serialize(n) => ctx.emit_dict(n, &row)?.into_any(),
                    }
                    .unbind(),
                );
            }
            if !self.buf.is_empty() {
                return Ok(true);
            }
        }
    }

    fn step<'py>(&mut self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyAny>>> {
        if self.buf.is_empty() && !self.done && !self.refill(py)? {
            return Ok(None);
        }
        Ok(self.buf.pop_front().map(|obj| obj.bind(py).clone()))
    }
}

#[pymethods]
impl RowIter {
    fn __iter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    fn __next__<'py>(&mut self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyAny>>> {
        match self.step(py) {
            // cursor_iter's finally: close the cursor on error; a close error
            // replaces the original, exactly like Python's try/finally.
            Err(e) => {
                self.done = true;
                // A finished generator yields nothing further: drop rows already emitted
                // from the failing chunk instead of serving them after the error.
                self.buf.clear();
                Err(match self.close_cursor(py) {
                    Ok(()) => e,
                    Err(ce) => ce,
                })
            }
            ok => ok,
        }
    }

    /// Explicit close, mirroring generator close() on stock's cursor_iter:
    /// wrapped generators call it from a finally on early abandonment.
    /// Idempotent.
    fn close(&mut self, py: Python<'_>) -> PyResult<()> {
        if !self.done {
            self.done = true;
            self.buf.clear();
            self.close_cursor(py)?;
        }
        Ok(())
    }
}

impl Drop for RowIter {
    fn drop(&mut self) {
        // Never call back into Python here: Drop can run during Py_Finalize,
        // where attaching the GIL is UB (segfault on teardown). The Python
        // generators wrapping this iterator call close() from a finally like
        // stock's cursor_iter does; anything else gets the cursor's own
        // driver-level dealloc, which closes it anyway.
        self.done = true;
    }
}

/// hydrate_iter(fetch, spec, ops, helpers) -> lazy chunked hydrate iterator.
#[pyfunction]
pub(crate) fn hydrate_iter<'py>(
    py: Python<'py>,
    fetch: Fetch<'py>,
    root_spec: Bound<'py, PyAny>,
    ops: Bound<'py, PyAny>,
    helpers: Bound<'py, PyList>,
) -> PyResult<RowIter> {
    let ncols = PlanArg::from_py(&ops, &helpers)?.plan().ops.len();
    let spec = match root_spec.cast::<ParsedModelSpec>() {
        Ok(h) => h.clone().unbind(),
        Err(_) => Py::new(
            py,
            ParsedModelSpec {
                node: ModelNode::parse(root_spec.extract()?, ncols)?,
            },
        )?,
    };
    RowIter::new(py, fetch, &ops, &helpers, Emit::Hydrate(spec))
}

/// convert_iter(fetch, kind, keys, ops, helpers) -> lazy chunked values() iterator.
#[pyfunction]
pub(crate) fn convert_iter<'py>(
    py: Python<'py>,
    fetch: Fetch<'py>,
    kind: u8,
    keys: Vec<Bound<'py, PyString>>,
    ops: Bound<'py, PyAny>,
    helpers: Bound<'py, PyList>,
) -> PyResult<RowIter> {
    let kind = RowKind::try_from(kind)?;
    let ncols = PlanArg::from_py(&ops, &helpers)?.plan().ops.len();
    check_kind_width(&kind, keys.len(), ncols)?;
    let keys = match kind {
        RowKind::Dict => intern_all(&keys),
        _ => Vec::new(),
    };
    RowIter::new(py, fetch, &ops, &helpers, Emit::Convert { kind, keys })
}

/// serialize_iter(fetch, spec, ops, helpers) -> lazy chunked serialize iterator.
#[pyfunction]
pub(crate) fn serialize_iter<'py>(
    py: Python<'py>,
    fetch: Fetch<'py>,
    root_spec: RawSerNode<'py>,
    ops: Bound<'py, PyAny>,
    helpers: Bound<'py, PyList>,
) -> PyResult<RowIter> {
    let ncols = PlanArg::from_py(&ops, &helpers)?.plan().ops.len();
    let node = SerNode::parse(root_spec, ncols)?;
    RowIter::new(py, fetch, &ops, &helpers, Emit::Serialize(node))
}

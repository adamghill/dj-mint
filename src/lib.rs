//! dj_mint: Rust row -> Django model instance hydration.
//!
//! Every entry point takes rows (tuples, or lists copied to tuples) - from a
//! PyList or a cursor - and a per-column conversion plan, and builds instances
//! the way Model.from_db ends up doing it for a model with no custom
//! __init__/from_db/init-signal listeners:
//!
//!   obj = model.__new__(model)           (PyType_GenericNew, no __init__)
//!   obj.__dict__[attname] = value        (one PyDict_SetItem per column, interned keys)
//!   obj._state = <ModelState copy>       (fresh ModelState whose __dict__ is a copy of state_proto)
//!
//! The Python side decides eligibility; this crate only validates that the
//! specs it is handed are internally consistent (column indexes in range,
//! helper indexes valid, ...), up front, before any row is touched.
//!
//! Module layout: ffi (raw CPython wrappers) -> convert (per-column plan) ->
//! spec (spec tuples) -> emit (row emitters) -> fetch/iter (cursor feeding).

mod convert;
mod emit;
mod fetch;
mod ffi;
mod iter;
mod spec;

use pyo3::prelude::*;

use crate::convert::{parse_plan, ParsedPlan};
use crate::emit::{convert_rows, flat_key, hydrate, hydrate_tree, serialize_tree};
use crate::fetch::{fetch_convert, fetch_hydrate, fetch_serialize};
use crate::iter::{convert_iter, hydrate_iter, serialize_iter, RowIter};
use crate::spec::{parse_spec, ParsedModelSpec};

// Free-threaded Python isn't tested, so importing this turns the GIL on there. That was PyO3's
// default until 0.28.
#[pymodule(gil_used = true)]
fn _djmint(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<ParsedModelSpec>()?;
    m.add_class::<ParsedPlan>()?;
    m.add_function(wrap_pyfunction!(parse_plan, m)?)?;
    m.add_function(wrap_pyfunction!(hydrate, m)?)?;
    m.add_function(wrap_pyfunction!(hydrate_tree, m)?)?;
    m.add_function(wrap_pyfunction!(convert_rows, m)?)?;
    m.add_function(wrap_pyfunction!(serialize_tree, m)?)?;
    m.add_function(wrap_pyfunction!(parse_spec, m)?)?;
    m.add_function(wrap_pyfunction!(fetch_hydrate, m)?)?;
    m.add_function(wrap_pyfunction!(fetch_convert, m)?)?;
    m.add_function(wrap_pyfunction!(fetch_serialize, m)?)?;
    m.add_class::<RowIter>()?;
    m.add_function(wrap_pyfunction!(hydrate_iter, m)?)?;
    m.add_function(wrap_pyfunction!(convert_iter, m)?)?;
    m.add_function(wrap_pyfunction!(serialize_iter, m)?)?;
    m.add_function(wrap_pyfunction!(flat_key, m)?)?;
    Ok(())
}

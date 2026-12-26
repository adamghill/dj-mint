//! Small safe wrappers around the raw CPython calls.

use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::ffi;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString, PyTuple, PyType};
use std::ptr;

// ---------------------------------------------------------------------------
// Small safe wrappers around the raw CPython calls.
// ---------------------------------------------------------------------------

// PyO3 0.28 dropped its declaration of this private function; CPython 3.11-3.15 still export it.
#[cfg(not(any(feature = "abi3", windows)))]
extern "C" {
    fn _PyDict_NewPresized(minused: ffi::Py_ssize_t) -> *mut ffi::PyObject;
}

/// PyDict::new presized to `n` entries: dicts filled all at once (values()
/// rows, serialize dicts, JSON objects) skip the growth-resize pass.
/// (_PyDict_NewPresized is private but stable since 3.5; there's no public
/// presize API.)
#[cfg(not(any(feature = "abi3", windows)))]
pub(crate) fn dict_new(py: Python<'_>, n: usize) -> PyResult<Bound<'_, PyDict>> {
    unsafe {
        Bound::from_owned_ptr_or_err(py, _PyDict_NewPresized(n as ffi::Py_ssize_t))?
            .cast_into::<PyDict>()
            .map_err(|e| e.into())
    }
}

/// The stable ABI has no presize API, and on Windows PyO3 links only the functions it declares
/// itself (raw-dylib): a plain dict (it grows as it's filled).
#[cfg(any(feature = "abi3", windows))]
pub(crate) fn dict_new(py: Python<'_>, _n: usize) -> PyResult<Bound<'_, PyDict>> {
    Ok(PyDict::new(py))
}

/// `d[k] = v` without pyo3's generic conversion machinery (this is the per-cell hot path).
#[inline]
pub(crate) fn dict_set<T>(
    d: &Bound<'_, PyDict>,
    k: &Bound<'_, PyString>,
    v: &Bound<'_, T>,
) -> PyResult<()> {
    // SAFETY: all three pointers are live, owned by the Bounds borrowed for this call.
    // PyDict_SetItem takes its own references to k and v.
    if unsafe { ffi::PyDict_SetItem(d.as_ptr(), k.as_ptr(), v.as_ptr()) } == 0 {
        Ok(())
    } else {
        Err(PyErr::fetch(d.py()))
    }
}

/// `cls.__new__(cls)` via `object.__new__` semantics (no `__init__`), plus the new instance's
/// `__dict__`.
pub(crate) fn new_instance<'py>(
    cls: &Bound<'py, PyType>,
    empty: &Bound<'py, PyTuple>,
) -> PyResult<(Bound<'py, PyAny>, Bound<'py, PyDict>)> {
    let py = cls.py();
    // SAFETY: cls and empty are live; PyType_GenericNew returns a new reference or NULL with an
    // exception set, which is exactly what from_owned_ptr_or_err expects.
    let obj = unsafe {
        Bound::from_owned_ptr_or_err(
            py,
            ffi::PyType_GenericNew(cls.as_type_ptr(), empty.as_ptr(), ptr::null_mut()),
        )?
    };
    // SAFETY: obj is live; PyObject_GenericGetDict returns a new reference to the instance dict
    // (creating it if needed) or NULL with an exception set (e.g. a type without __dict__).
    let dict = unsafe {
        Bound::from_owned_ptr_or_err(
            py,
            ffi::PyObject_GenericGetDict(obj.as_ptr(), ptr::null_mut()),
        )?
    };
    Ok((obj, dict.cast_into::<PyDict>()?))
}

/// Item `i` of a row tuple, borrowed. Panics (-> PanicException) if `i` is out of range; spec
/// validation makes that unreachable, the check is a cheap backstop.
#[inline]
pub(crate) fn cell<'a, 'py>(row: &'a Bound<'py, PyTuple>, i: usize) -> Borrowed<'a, 'py, PyAny> {
    assert!(
        i < row.len(),
        "column {i} out of range for row of {}",
        row.len()
    );
    // SAFETY: bounds checked above, and tuples are immutable, so the item stays alive for as
    // long as `row` does.
    #[cfg(not(feature = "abi3"))]
    unsafe {
        row.get_borrowed_item_unchecked(i)
    }
    #[cfg(feature = "abi3")]
    row.get_borrowed_item(i).expect("index checked above")
}

/// A row as a tuple with at least `min_width` items. List rows are copied: helpers run
/// arbitrary Python code mid-row, which could otherwise resize a list under us.
pub(crate) fn row_tuple(row: Bound<'_, PyAny>, min_width: usize) -> PyResult<Bound<'_, PyTuple>> {
    let t = match row.cast_into::<PyTuple>() {
        Ok(t) => t,
        Err(e) => e
            .into_inner()
            .cast::<PyList>()
            .map_err(|_| PyTypeError::new_err("rows must be tuples or lists"))?
            .to_tuple(),
    };
    if t.len() < min_width {
        return Err(PyValueError::new_err(format!(
            "row has {} values, expected at least {min_width}",
            t.len()
        )));
    }
    Ok(t)
}

/// The interned equivalent of `s` (interned keys make the per-cell dict stores cheaper). Django's
/// attnames are usually interned already, which makes this a no-op lookup.
pub(crate) fn intern<'py>(s: &Bound<'py, PyString>) -> Bound<'py, PyString> {
    let mut p = s.clone().into_ptr();
    // SAFETY: `p` is an owned reference to a str. PyUnicode_InternInPlace either leaves it alone
    // or swaps in the interned equivalent, releasing the old reference; either way `p` ends up
    // as an owned reference to a str.
    unsafe {
        ffi::PyUnicode_InternInPlace(&mut p);
        Bound::from_owned_ptr(s.py(), p).cast_into_unchecked()
    }
}

pub(crate) fn intern_all(names: &[Bound<'_, PyString>]) -> Vec<Py<PyString>> {
    names.iter().map(|s| intern(s).unbind()).collect()
}

pub(crate) fn check_cols(cols: &[usize], ncols: usize) -> PyResult<()> {
    match cols.iter().find(|&&c| c >= ncols) {
        Some(bad) => Err(PyValueError::new_err(format!(
            "column index {bad} out of range for {ncols} columns"
        ))),
        None => Ok(()),
    }
}

/// Absolute row column of a related node's pk (the NULL existence check).
pub(crate) fn pk_col(cols: &[usize], pk_pos: isize) -> PyResult<usize> {
    usize::try_from(pk_pos)
        .ok()
        .and_then(|p| cols.get(p).copied())
        .ok_or_else(|| PyValueError::new_err(format!("pk_pos {pk_pos} out of range")))
}

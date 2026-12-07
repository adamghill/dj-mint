//! dj_mint: Rust row -> Django model instance hydration (prototype).
//!
//! `hydrate(model, attnames, rows, state_cls, state_proto)` builds one instance per row the way
//! `Model.from_db` ends up doing it for a model with no custom __init__/from_db/init-signal
//! listeners and no deferred fields:
//!
//!   obj = model.__new__(model)           (PyType_GenericNew, no __init__)
//!   obj.__dict__[attname] = value        (one PyDict_SetItem per column, interned keys)
//!   obj._state = <ModelState copy>       (fresh ModelState whose __dict__ is a copy of state_proto)
//!
//! The Python side decides eligibility; this function does no semantic checks of its own.

use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::ffi;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString, PyTuple, PyType};
use std::ptr;

fn last_err(py: Python<'_>) -> PyErr {
    PyErr::take(py).unwrap_or_else(|| PyTypeError::new_err("unknown error from CPython API"))
}

#[pyfunction]
fn hydrate<'py>(
    py: Python<'py>,
    model: &Bound<'py, PyType>,
    attnames: &Bound<'py, PyList>,
    rows: &Bound<'py, PyList>,
    state_cls: &Bound<'py, PyType>,
    state_proto: &Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyList>> {
    let ncols = attnames.len();
    let mut keys: Vec<Bound<'py, PyString>> = Vec::with_capacity(ncols);
    for k in attnames.iter() {
        let s = k
            .cast_into::<PyString>()
            .map_err(|_| PyTypeError::new_err("attnames must be str"))?;
        keys.push(PyString::intern(py, s.to_str()?));
    }
    let state_key = PyString::intern(py, "_state");
    let empty = PyTuple::empty(py);
    let nrows = rows.len();
    let mut objs: Vec<Bound<'py, PyAny>> = Vec::with_capacity(nrows);

    for row in rows.iter() {
        unsafe {
            let rp = row.as_ptr();
            let is_tuple = ffi::PyTuple_Check(rp) != 0;
            let is_list = !is_tuple && ffi::PyList_Check(rp) != 0;
            if !is_tuple && !is_list {
                return Err(PyTypeError::new_err("rows must be tuples or lists"));
            }
            let width = if is_tuple {
                ffi::PyTuple_GET_SIZE(rp)
            } else {
                ffi::PyList_GET_SIZE(rp)
            } as usize;
            if width != ncols {
                return Err(PyValueError::new_err(format!(
                    "row has {width} values, expected {ncols}"
                )));
            }

            let obj = ffi::PyType_GenericNew(model.as_type_ptr(), empty.as_ptr(), ptr::null_mut());
            if obj.is_null() {
                return Err(last_err(py));
            }
            let obj_b = Bound::from_owned_ptr(py, obj);
            let d = ffi::PyObject_GenericGetDict(obj, ptr::null_mut());
            if d.is_null() {
                return Err(last_err(py));
            }
            let d_b = Bound::from_owned_ptr(py, d);

            for (i, k) in keys.iter().enumerate() {
                let v = if is_tuple {
                    ffi::PyTuple_GET_ITEM(rp, i as isize)
                } else {
                    ffi::PyList_GET_ITEM(rp, i as isize)
                };
                if ffi::PyDict_SetItem(d_b.as_ptr(), k.as_ptr(), v) != 0 {
                    return Err(last_err(py));
                }
            }

            let st =
                ffi::PyType_GenericNew(state_cls.as_type_ptr(), empty.as_ptr(), ptr::null_mut());
            if st.is_null() {
                return Err(last_err(py));
            }
            let st_b = Bound::from_owned_ptr(py, st);
            let sd = ffi::PyObject_GenericGetDict(st, ptr::null_mut());
            if sd.is_null() {
                return Err(last_err(py));
            }
            // Merge into the object's own dict (like from_db's
            // new_state.__dict__.update(state)): GenericSetDict doesn't
            // populate 3.13's inline values, so attribute reads miss them.
            if ffi::PyDict_Merge(sd, state_proto.as_ptr(), 1) != 0 {
                return Err(last_err(py));
            }
            if ffi::PyDict_SetItem(d_b.as_ptr(), state_key.as_ptr(), st_b.as_ptr()) != 0 {
                return Err(last_err(py));
            }
            objs.push(obj_b);
        }
    }
    PyList::new(py, objs)
}

// ---------------------------------------------------------------------------
// convert_hydrate: hydrate from RAW driver rows, applying a per-column op plan.
// ops[i]: 0 = pass through, 1 = parse JSON in Rust, 2 = int->bool,
//         >=3 = call helpers[op - 3](value) (real Django converter callables).
// ---------------------------------------------------------------------------

fn json_to_py<'py>(py: Python<'py>, v: &serde_json::Value) -> PyResult<Bound<'py, PyAny>> {
    use serde_json::Value;
    Ok(match v {
        Value::Null => py.None().into_bound(py),
        Value::Bool(b) => pyo3::types::PyBool::new(py, *b).to_owned().into_any(),
        Value::Number(n) => {
            // arbitrary_precision keeps the literal; convert it the way json.loads
            // does (int(literal) / float(literal)) so big ints stay exact and
            // floats round identically.
            let lit = n.as_str();
            if let Ok(i) = lit.parse::<i64>() {
                i.into_pyobject(py)?.into_any()
            } else {
                let pys = PyString::new(py, lit);
                // int(lit) / float(lit) via the builtins, matching json.loads.
                let ty: Bound<PyType> = if lit.contains(['.', 'e', 'E']) {
                    py.get_type::<pyo3::types::PyFloat>()
                } else {
                    py.get_type::<pyo3::types::PyInt>()
                };
                ty.call1((pys,))?
            }
        }
        Value::String(s) => PyString::new(py, s).into_any(),
        Value::Array(items) => {
            let out: Vec<Bound<PyAny>> = items
                .iter()
                .map(|it| json_to_py(py, it))
                .collect::<PyResult<_>>()?;
            PyList::new(py, out)?.into_any()
        }
        Value::Object(map) => {
            let d = PyDict::new(py);
            for (k, val) in map {
                d.set_item(PyString::new(py, k), json_to_py(py, val)?)?;
            }
            d.into_any()
        }
    })
}

/// Native JSON parse of a str/bytes cell. None when the value isn't str/bytes or
/// isn't JSON serde can represent exactly (NaN, lone surrogates, invalid, ...).
#[allow(clippy::needless_lifetimes)]
unsafe fn try_native_json<'py>(
    py: Python<'py>,
    v: *mut ffi::PyObject,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let bytes: &[u8] = if ffi::PyUnicode_Check(v) != 0 {
        let mut size: ffi::Py_ssize_t = 0;
        let p = ffi::PyUnicode_AsUTF8AndSize(v, &mut size);
        if p.is_null() {
            ffi::PyErr_Clear(); // e.g. lone surrogates: let the Python converter decide
            return Ok(None);
        }
        std::slice::from_raw_parts(p as *const u8, size as usize)
    } else if ffi::PyBytes_Check(v) != 0 {
        std::slice::from_raw_parts(
            ffi::PyBytes_AsString(v) as *const u8,
            ffi::Py_SIZE(v) as usize,
        )
    } else {
        return Ok(None);
    };
    match serde_json::from_slice::<serde_json::Value>(bytes) {
        Ok(j) => json_to_py(py, &j).map(Some),
        Err(_) => Ok(None),
    }
}

fn convert_cell<'py>(
    py: Python<'py>,
    op: i64,
    v: *mut ffi::PyObject,
    helpers: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyAny>> {
    unsafe {
        match op {
            n if n < 0 => {
                // JSON with exact-semantics fallback: native parse when it can be
                // represented, else the real Django converter (helpers[-n - 1]).
                if v == ffi::Py_None() {
                    return Ok(Bound::from_borrowed_ptr(py, v));
                }
                if let Some(out) = try_native_json(py, v)? {
                    return Ok(out);
                }
                let f = helpers.get_item((-n - 1) as usize)?;
                f.call1((Bound::from_borrowed_ptr(py, v),))
            }
            0 => Ok(Bound::from_borrowed_ptr(py, v)),
            1 => {
                if v == ffi::Py_None() {
                    return Ok(Bound::from_borrowed_ptr(py, v));
                }
                if ffi::PyUnicode_Check(v) != 0 {
                    let mut size: ffi::Py_ssize_t = 0;
                    let p = ffi::PyUnicode_AsUTF8AndSize(v, &mut size);
                    if p.is_null() {
                        return Err(last_err(py));
                    }
                    let s = std::slice::from_raw_parts(p as *const u8, size as usize);
                    return match serde_json::from_slice::<serde_json::Value>(s) {
                        Ok(j) => json_to_py(py, &j),
                        Err(e) => Err(PyValueError::new_err(format!("invalid JSON: {e}"))),
                    };
                }
                if ffi::PyBytes_Check(v) != 0 {
                    let p = ffi::PyBytes_AsString(v);
                    let n = ffi::Py_SIZE(v) as usize;
                    let s = std::slice::from_raw_parts(p as *const u8, n);
                    return match serde_json::from_slice::<serde_json::Value>(s) {
                        Ok(j) => json_to_py(py, &j),
                        Err(e) => Err(PyValueError::new_err(format!("invalid JSON: {e}"))),
                    };
                }
                // Mirrors JSONField.from_db_value's KeyTransform passthrough.
                Ok(Bound::from_borrowed_ptr(py, v))
            }
            2 => {
                // Mimic convert_booleanfield_value: bool(v) if v in (1, 0) else v.
                let is_true = ffi::Py_True() == v;
                let is_false = ffi::Py_False() == v;
                if is_true || is_false {
                    return Ok(Bound::from_borrowed_ptr(py, v));
                }
                let mut one = false;
                let mut zero = false;
                if ffi::PyLong_Check(v) != 0 {
                    let x = ffi::PyLong_AsLongLong(v);
                    if x == -1 && !ffi::PyErr_Occurred().is_null() {
                        ffi::PyErr_Clear(); // overflow: not 0/1, pass through
                    }
                    one = x == 1;
                    zero = x == 0;
                } else if ffi::PyFloat_Check(v) != 0 {
                    let x = ffi::PyFloat_AsDouble(v);
                    one = x == 1.0;
                    zero = x == 0.0;
                }
                if one || zero {
                    let b = pyo3::types::PyBool::new(py, one);
                    Ok(b.to_owned().into_any())
                } else {
                    Ok(Bound::from_borrowed_ptr(py, v))
                }
            }
            n => {
                let idx = (n - 3) as usize;
                let f = helpers.get_item(idx)?;
                let arg = Bound::from_borrowed_ptr(py, v);
                f.call1((arg,))
            }
        }
    }
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn convert_hydrate<'py>(
    py: Python<'py>,
    model: &Bound<'py, PyType>,
    attnames: &Bound<'py, PyList>,
    rows: &Bound<'py, PyList>,
    state_cls: &Bound<'py, PyType>,
    state_proto: &Bound<'py, PyDict>,
    ops: Vec<i64>,
    helpers: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let ncols = attnames.len();
    if ops.len() != ncols {
        return Err(PyValueError::new_err(format!(
            "ops has {} entries, expected {ncols}",
            ops.len()
        )));
    }
    let mut keys: Vec<Bound<'py, PyString>> = Vec::with_capacity(ncols);
    for k in attnames.iter() {
        let s = k
            .cast_into::<PyString>()
            .map_err(|_| PyTypeError::new_err("attnames must be str"))?;
        keys.push(PyString::intern(py, s.to_str()?));
    }
    let state_key = PyString::intern(py, "_state");
    let empty = PyTuple::empty(py);
    let nrows = rows.len();
    let mut objs: Vec<Bound<'py, PyAny>> = Vec::with_capacity(nrows);

    for row in rows.iter() {
        unsafe {
            let rp = row.as_ptr();
            let is_tuple = ffi::PyTuple_Check(rp) != 0;
            let is_list = !is_tuple && ffi::PyList_Check(rp) != 0;
            if !is_tuple && !is_list {
                return Err(PyTypeError::new_err("rows must be tuples or lists"));
            }
            let width = if is_tuple {
                ffi::PyTuple_GET_SIZE(rp)
            } else {
                ffi::PyList_GET_SIZE(rp)
            } as usize;
            if width != ncols {
                return Err(PyValueError::new_err(format!(
                    "row has {width} values, expected {ncols}"
                )));
            }

            let obj = ffi::PyType_GenericNew(model.as_type_ptr(), empty.as_ptr(), ptr::null_mut());
            if obj.is_null() {
                return Err(last_err(py));
            }
            let obj_b = Bound::from_owned_ptr(py, obj);
            let d = ffi::PyObject_GenericGetDict(obj, ptr::null_mut());
            if d.is_null() {
                return Err(last_err(py));
            }
            let d_b = Bound::from_owned_ptr(py, d);

            for (i, k) in keys.iter().enumerate() {
                let v = if is_tuple {
                    ffi::PyTuple_GET_ITEM(rp, i as isize)
                } else {
                    ffi::PyList_GET_ITEM(rp, i as isize)
                };
                let val = convert_cell(py, ops[i], v, helpers)?;
                if ffi::PyDict_SetItem(d_b.as_ptr(), k.as_ptr(), val.as_ptr()) != 0 {
                    return Err(last_err(py));
                }
            }

            let st =
                ffi::PyType_GenericNew(state_cls.as_type_ptr(), empty.as_ptr(), ptr::null_mut());
            if st.is_null() {
                return Err(last_err(py));
            }
            let st_b = Bound::from_owned_ptr(py, st);
            let sd = ffi::PyObject_GenericGetDict(st, ptr::null_mut());
            if sd.is_null() {
                return Err(last_err(py));
            }
            // Merge into the object's own dict (like from_db's
            // new_state.__dict__.update(state)): GenericSetDict doesn't
            // populate 3.13's inline values, so attribute reads miss them.
            if ffi::PyDict_Merge(sd, state_proto.as_ptr(), 1) != 0 {
                return Err(last_err(py));
            }
            if ffi::PyDict_SetItem(d_b.as_ptr(), state_key.as_ptr(), st_b.as_ptr()) != 0 {
                return Err(last_err(py));
            }
            objs.push(obj_b);
        }
    }
    PyList::new(py, objs)
}

// ---------------------------------------------------------------------------
// hydrate_tree: hydrate rows for a select_related() column layout. The Python
// side walks klass_info["related_klass_infos"] the way RelatedPopulator does
// and passes a recursive spec:
//
//   node = (model, attnames, cols, pk_pos, children, local, remote,
//           state_cls, state_proto)
//
// attnames/cols are parallel lists (cols are absolute row indexes).
// pk_pos: index into cols of the pk used for the NULL existence check; -1 for
// the root (always built). local/remote are setter tuples (kind, payload):
// kind 0 = none, 1 = set fields_cache[payload], 2 = call payload(target, value).
// ---------------------------------------------------------------------------

enum Setter<'py> {
    None_,
    Cache(Bound<'py, PyString>),
    Call(Bound<'py, PyAny>),
    // if value: value._state.fields_cache[name] = target
    RemoteCache(Bound<'py, PyString>),
    // setattr(value, name, target)
    SetAttr(Bound<'py, PyString>),
}

struct SpecNode<'py> {
    model: Bound<'py, PyType>,
    keys: Vec<Bound<'py, PyString>>,
    cols: Vec<usize>,
    pk_pos: isize,
    children: Vec<SpecNode<'py>>,
    local: Setter<'py>,
    remote: Setter<'py>,
    state_cls: Bound<'py, PyType>,
    state_proto: Bound<'py, PyDict>,
    // (name, col) pairs from compiler.annotation_col_map; applied with setattr
    // after _state, exactly like ModelIterable's annotation loop.
    extras: Vec<(Bound<'py, PyString>, usize)>,
}

fn parse_setter<'py>(spec: &Bound<'py, PyTuple>) -> PyResult<Setter<'py>> {
    let kind: i64 = spec.get_item(0)?.extract()?;
    match kind {
        0 => Ok(Setter::None_),
        1 => {
            let name = spec.get_item(1)?.cast_into::<PyString>()?;
            let py = spec.py();
            Ok(Setter::Cache(PyString::intern(py, name.to_str()?)))
        }
        2 => Ok(Setter::Call(spec.get_item(1)?)),
        3 => {
            let name = spec.get_item(1)?.cast_into::<PyString>()?;
            let py = spec.py();
            Ok(Setter::RemoteCache(PyString::intern(py, name.to_str()?)))
        }
        4 => {
            let name = spec.get_item(1)?.cast_into::<PyString>()?;
            let py = spec.py();
            Ok(Setter::SetAttr(PyString::intern(py, name.to_str()?)))
        }
        _ => Err(PyValueError::new_err(format!("unknown setter kind {kind}"))),
    }
}

fn check_cols(cols: &[usize], pk_pos: isize, ncols: usize, is_root: bool) -> PyResult<()> {
    if let Some(&bad) = cols.iter().find(|&&c| c >= ncols) {
        return Err(PyValueError::new_err(format!(
            "column index {bad} out of range for {ncols} columns"
        )));
    }
    if !is_root && (pk_pos < 0 || pk_pos as usize >= cols.len()) {
        return Err(PyValueError::new_err(format!(
            "pk_pos {pk_pos} out of range"
        )));
    }
    Ok(())
}

fn parse_node<'py>(
    spec: &Bound<'py, PyTuple>,
    ncols: usize,
    is_root: bool,
) -> PyResult<SpecNode<'py>> {
    let py = spec.py();
    let model = spec.get_item(0)?.cast_into::<PyType>()?;
    let attnames = spec.get_item(1)?.cast_into::<PyList>()?;
    let cols: Vec<usize> = spec.get_item(2)?.extract()?;
    if cols.len() != attnames.len() {
        return Err(PyValueError::new_err("attnames/cols length mismatch"));
    }
    let mut keys = Vec::with_capacity(attnames.len());
    for k in attnames.iter() {
        let s = k
            .cast_into::<PyString>()
            .map_err(|_| PyTypeError::new_err("attnames must be str"))?;
        keys.push(PyString::intern(py, s.to_str()?));
    }
    let children_t = spec.get_item(4)?.cast_into::<PyTuple>()?;
    let mut children = Vec::with_capacity(children_t.len());
    for c in children_t.iter() {
        children.push(parse_node(c.cast::<PyTuple>()?, ncols, false)?);
    }
    let pk_pos: isize = spec.get_item(3)?.extract()?;
    check_cols(&cols, pk_pos, ncols, is_root)?;
    let mut extras = Vec::new();
    if spec.len() > 9 {
        for e in spec.get_item(9)?.cast_into::<PyList>()?.iter() {
            let pair = e.cast::<PyTuple>()?;
            let name = pair.get_item(0)?.cast_into::<PyString>()?;
            let col: usize = pair.get_item(1)?.extract()?;
            if col >= ncols {
                return Err(PyValueError::new_err(format!(
                    "extra column index {col} out of range for {ncols} columns"
                )));
            }
            extras.push((PyString::intern(py, name.to_str()?), col));
        }
    }
    Ok(SpecNode {
        model,
        keys,
        cols,
        pk_pos,
        children,
        local: parse_setter(spec.get_item(5)?.cast::<PyTuple>()?)?,
        remote: parse_setter(spec.get_item(6)?.cast::<PyTuple>()?)?,
        state_cls: spec.get_item(7)?.cast_into::<PyType>()?,
        state_proto: spec.get_item(8)?.cast_into::<PyDict>()?,
        extras,
    })
}

unsafe fn row_item(rp: *mut ffi::PyObject, is_tuple: bool, i: usize) -> *mut ffi::PyObject {
    if is_tuple {
        ffi::PyTuple_GET_ITEM(rp, i as isize)
    } else {
        ffi::PyList_GET_ITEM(rp, i as isize)
    }
}

#[allow(clippy::too_many_arguments)]
unsafe fn build_obj<'py>(
    py: Python<'py>,
    node: &SpecNode<'py>,
    rp: *mut ffi::PyObject,
    is_tuple: bool,
    ops: &[i64],
    helpers: &Bound<'py, PyList>,
    empty: &Bound<'py, PyTuple>,
    state_key: &Bound<'py, PyString>,
    fields_cache_key: &Bound<'py, PyString>,
    state_attr: &Bound<'py, PyString>,
) -> PyResult<Bound<'py, PyAny>> {
    let obj = ffi::PyType_GenericNew(node.model.as_type_ptr(), empty.as_ptr(), ptr::null_mut());
    if obj.is_null() {
        return Err(last_err(py));
    }
    let obj_b = Bound::from_owned_ptr(py, obj);
    let d = ffi::PyObject_GenericGetDict(obj, ptr::null_mut());
    if d.is_null() {
        return Err(last_err(py));
    }
    let d_b = Bound::from_owned_ptr(py, d);

    for (i, k) in node.keys.iter().enumerate() {
        let v = row_item(rp, is_tuple, node.cols[i]);
        let val = convert_cell(py, ops[node.cols[i]], v, helpers)?;
        if ffi::PyDict_SetItem(d_b.as_ptr(), k.as_ptr(), val.as_ptr()) != 0 {
            return Err(last_err(py));
        }
    }

    let st = ffi::PyType_GenericNew(
        node.state_cls.as_type_ptr(),
        empty.as_ptr(),
        ptr::null_mut(),
    );
    if st.is_null() {
        return Err(last_err(py));
    }
    let st_b = Bound::from_owned_ptr(py, st);
    let sd = ffi::PyObject_GenericGetDict(st, ptr::null_mut());
    if sd.is_null() {
        return Err(last_err(py));
    }
    // Merge into the object's own dict (GenericSetDict doesn't populate
    // 3.13's inline values).
    if ffi::PyDict_Merge(sd, node.state_proto.as_ptr(), 1) != 0 {
        return Err(last_err(py));
    }
    if ffi::PyDict_SetItem(d_b.as_ptr(), state_key.as_ptr(), st_b.as_ptr()) != 0 {
        return Err(last_err(py));
    }

    for (name, col) in &node.extras {
        let v = row_item(rp, is_tuple, *col);
        let val = convert_cell(py, ops[*col], v, helpers)?;
        obj_b.setattr(name, val)?;
    }

    for child in &node.children {
        populate(
            py,
            child,
            rp,
            is_tuple,
            &obj_b,
            ops,
            helpers,
            empty,
            state_key,
            fields_cache_key,
            state_attr,
        )?;
    }
    Ok(obj_b)
}

#[allow(clippy::too_many_arguments)]
unsafe fn populate<'py>(
    py: Python<'py>,
    node: &SpecNode<'py>,
    rp: *mut ffi::PyObject,
    is_tuple: bool,
    from_obj: &Bound<'py, PyAny>,
    ops: &[i64],
    helpers: &Bound<'py, PyList>,
    empty: &Bound<'py, PyTuple>,
    state_key: &Bound<'py, PyString>,
    fields_cache_key: &Bound<'py, PyString>,
    state_attr: &Bound<'py, PyString>,
) -> PyResult<()> {
    let pkv = row_item(rp, is_tuple, node.cols[node.pk_pos as usize]);
    let mut obj_opt: Option<Bound<PyAny>> = None;
    if pkv != ffi::Py_None() {
        obj_opt = Some(build_obj(
            py,
            node,
            rp,
            is_tuple,
            ops,
            helpers,
            empty,
            state_key,
            fields_cache_key,
            state_attr,
        )?);
    }
    let none = py.None().into_bound(py);
    let child: &Bound<PyAny> = obj_opt.as_ref().unwrap_or(&none);
    apply_setter(&node.local, from_obj, child, fields_cache_key, state_attr)?;
    if let Some(ref o) = obj_opt {
        apply_setter(&node.remote, o, from_obj, fields_cache_key, state_attr)?;
    }
    Ok(())
}

fn apply_setter<'py>(
    s: &Setter<'py>,
    target: &Bound<'py, PyAny>,
    value: &Bound<'py, PyAny>,
    fields_cache_key: &Bound<'py, PyString>,
    state_attr: &Bound<'py, PyString>,
) -> PyResult<()> {
    match s {
        Setter::None_ => Ok(()),
        Setter::Cache(name) => {
            let state = target.getattr(state_attr)?;
            let fc = state.getattr(fields_cache_key)?;
            fc.cast::<PyDict>()?.set_item(name, value)
        }
        Setter::Call(f) => {
            f.call1((target, value))?;
            Ok(())
        }
        Setter::RemoteCache(name) => {
            if !value.is_truthy()? {
                return Ok(());
            }
            let state = value.getattr(state_attr)?;
            let fc = state.getattr(fields_cache_key)?;
            fc.cast::<PyDict>()?.set_item(name, target)
        }
        Setter::SetAttr(name) => value.setattr(name, target),
    }
}

#[pyfunction]
fn hydrate_tree<'py>(
    py: Python<'py>,
    root_spec: &Bound<'py, PyTuple>,
    rows: &Bound<'py, PyList>,
    ops: Vec<i64>,
    helpers: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let root = parse_node(root_spec, ops.len(), true)?;
    let state_key = PyString::intern(py, "_state");
    let fields_cache_key = PyString::intern(py, "fields_cache");
    let state_attr = PyString::intern(py, "_state");
    let empty = PyTuple::empty(py);
    let nrows = rows.len();
    let mut objs: Vec<Bound<'py, PyAny>> = Vec::with_capacity(nrows);

    for row in rows.iter() {
        unsafe {
            let rp = row.as_ptr();
            let is_tuple = ffi::PyTuple_Check(rp) != 0;
            let is_list = !is_tuple && ffi::PyList_Check(rp) != 0;
            if !is_tuple && !is_list {
                return Err(PyTypeError::new_err("rows must be tuples or lists"));
            }
            let width = if is_tuple {
                ffi::PyTuple_GET_SIZE(rp)
            } else {
                ffi::PyList_GET_SIZE(rp)
            } as usize;
            if width < ops.len() {
                return Err(PyValueError::new_err(format!(
                    "row has {width} values, expected at least {}",
                    ops.len()
                )));
            }
            objs.push(build_obj(
                py,
                &root,
                rp,
                is_tuple,
                &ops,
                helpers,
                &empty,
                &state_key,
                &fields_cache_key,
                &state_attr,
            )?);
        }
    }
    PyList::new(py, objs)
}

// ---------------------------------------------------------------------------
// convert_rows: values()/values_list() emission from RAW rows.
// kind: 0 = dict per row (keys[i] -> converted value), 1 = tuple per row,
//       2 = scalar per row (first column only, values_list(flat=True)).
// ---------------------------------------------------------------------------

#[pyfunction]
fn convert_rows<'py>(
    py: Python<'py>,
    kind: u8,
    keys: &Bound<'py, PyList>,
    rows: &Bound<'py, PyList>,
    ops: Vec<i64>,
    helpers: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let ncols = match kind {
        0 => keys.len(),
        1 => ops.len(),
        2 => 1,
        _ => return Err(PyValueError::new_err(format!("unknown kind {kind}"))),
    };
    if ops.len() < ncols {
        return Err(PyValueError::new_err(format!(
            "ops has {} entries, need at least {ncols}",
            ops.len()
        )));
    }
    let mut interned: Vec<Bound<'py, PyString>> = Vec::with_capacity(ncols);
    if kind == 0 {
        for k in keys.iter().take(ncols) {
            let s = k
                .cast_into::<PyString>()
                .map_err(|_| PyTypeError::new_err("keys must be str"))?;
            interned.push(PyString::intern(py, s.to_str()?));
        }
    }
    let mut out: Vec<Bound<'py, PyAny>> = Vec::with_capacity(rows.len());
    for row in rows.iter() {
        unsafe {
            let rp = row.as_ptr();
            let is_tuple = ffi::PyTuple_Check(rp) != 0;
            let is_list = !is_tuple && ffi::PyList_Check(rp) != 0;
            if !is_tuple && !is_list {
                return Err(PyTypeError::new_err("rows must be tuples or lists"));
            }
            let width = if is_tuple {
                ffi::PyTuple_GET_SIZE(rp)
            } else {
                ffi::PyList_GET_SIZE(rp)
            } as usize;
            if width < ops.len() {
                return Err(PyValueError::new_err(format!(
                    "row has {width} values, expected at least {}",
                    ops.len()
                )));
            }
            let obj: Bound<PyAny> = match kind {
                0 => {
                    let d = PyDict::new(py);
                    for i in 0..ncols {
                        let v = row_item(rp, is_tuple, i);
                        let val = convert_cell(py, ops[i], v, helpers)?;
                        d.set_item(interned[i].clone(), val)?;
                    }
                    d.into_any()
                }
                1 => {
                    // Like results_iter(tuple_expected=True): converters apply to
                    // the first ops.len() columns, any trailing ones pass through.
                    let mut vals: Vec<Bound<PyAny>> = Vec::with_capacity(width);
                    for i in 0..width {
                        let v = row_item(rp, is_tuple, i);
                        let val = match ops.get(i) {
                            Some(&op) if i < ncols => convert_cell(py, op, v, helpers)?,
                            _ => Bound::from_borrowed_ptr(py, v),
                        };
                        vals.push(val);
                    }
                    PyTuple::new(py, vals)?.into_any()
                }
                2 => {
                    let v = row_item(rp, is_tuple, 0);
                    convert_cell(py, ops[0], v, helpers)?
                }
                _ => return Err(PyValueError::new_err(format!("unknown kind {kind}"))),
            };
            out.push(obj);
        }
    }
    PyList::new(py, out)
}

// ---------------------------------------------------------------------------
// serialize_tree: emit nested dicts straight from rows - the serialize side of
// the same spec idea as hydrate_tree, but no model objects are ever built.
//
//   node = (out_keys, cols, pk_pos, children)
//   children = tuple of (child_key, node)
//
// pk_pos indexes cols for the related-object NULL existence check (-1 = always
// emit, used for the root). Same ops/helpers conversion plan as hydrate_tree.
// ---------------------------------------------------------------------------

struct SerNode<'py> {
    keys: Vec<Bound<'py, PyString>>,
    cols: Vec<usize>,
    pk_pos: isize,
    children: Vec<(Bound<'py, PyString>, SerNode<'py>)>,
}

fn parse_ser_node<'py>(
    spec: &Bound<'py, PyTuple>,
    ncols: usize,
    is_root: bool,
) -> PyResult<SerNode<'py>> {
    let py = spec.py();
    let keys_l = spec.get_item(0)?.cast_into::<PyList>()?;
    let cols: Vec<usize> = spec.get_item(1)?.extract()?;
    if cols.len() != keys_l.len() {
        return Err(PyValueError::new_err("keys/cols length mismatch"));
    }
    let mut keys = Vec::with_capacity(keys_l.len());
    for k in keys_l.iter() {
        let s = k
            .cast_into::<PyString>()
            .map_err(|_| PyTypeError::new_err("keys must be str"))?;
        keys.push(PyString::intern(py, s.to_str()?));
    }
    let children_t = spec.get_item(3)?.cast_into::<PyTuple>()?;
    let mut children = Vec::with_capacity(children_t.len());
    for c in children_t.iter() {
        let pair = c.cast::<PyTuple>()?;
        let name = pair.get_item(0)?.cast_into::<PyString>()?;
        children.push((
            PyString::intern(py, name.to_str()?),
            parse_ser_node(pair.get_item(1)?.cast::<PyTuple>()?, ncols, false)?,
        ));
    }
    let pk_pos: isize = spec.get_item(2)?.extract()?;
    check_cols(&cols, pk_pos, ncols, is_root)?;
    Ok(SerNode {
        keys,
        cols,
        pk_pos,
        children,
    })
}

#[allow(clippy::too_many_arguments)]
unsafe fn emit_dict<'py>(
    py: Python<'py>,
    node: &SerNode<'py>,
    rp: *mut ffi::PyObject,
    is_tuple: bool,
    ops: &[i64],
    helpers: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    for (i, k) in node.keys.iter().enumerate() {
        let v = row_item(rp, is_tuple, node.cols[i]);
        d.set_item(k, convert_cell(py, ops[node.cols[i]], v, helpers)?)?;
    }
    for (name, child) in &node.children {
        let pkv = row_item(rp, is_tuple, child.cols[child.pk_pos as usize]);
        let val: Bound<PyAny> = if pkv == ffi::Py_None() {
            py.None().into_bound(py)
        } else {
            emit_dict(py, child, rp, is_tuple, ops, helpers)?.into_any()
        };
        d.set_item(name, val)?;
    }
    Ok(d)
}

#[pyfunction]
fn serialize_tree<'py>(
    py: Python<'py>,
    root_spec: &Bound<'py, PyTuple>,
    rows: &Bound<'py, PyList>,
    ops: Vec<i64>,
    helpers: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let root = parse_ser_node(root_spec, ops.len(), true)?;
    let mut out: Vec<Bound<'py, PyAny>> = Vec::with_capacity(rows.len());
    for row in rows.iter() {
        unsafe {
            let rp = row.as_ptr();
            let is_tuple = ffi::PyTuple_Check(rp) != 0;
            let is_list = !is_tuple && ffi::PyList_Check(rp) != 0;
            if !is_tuple && !is_list {
                return Err(PyTypeError::new_err("rows must be tuples or lists"));
            }
            let width = if is_tuple {
                ffi::PyTuple_GET_SIZE(rp)
            } else {
                ffi::PyList_GET_SIZE(rp)
            } as usize;
            if width < ops.len() {
                return Err(PyValueError::new_err(format!(
                    "row has {width} values, expected at least {}",
                    ops.len()
                )));
            }
            out.push(emit_dict(py, &root, rp, is_tuple, &ops, helpers)?.into_any());
        }
    }
    PyList::new(py, out)
}

#[pymodule]
fn _djmint(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(hydrate, m)?)?;
    m.add_function(wrap_pyfunction!(convert_hydrate, m)?)?;
    m.add_function(wrap_pyfunction!(hydrate_tree, m)?)?;
    m.add_function(wrap_pyfunction!(convert_rows, m)?)?;
    m.add_function(wrap_pyfunction!(serialize_tree, m)?)?;
    Ok(())
}

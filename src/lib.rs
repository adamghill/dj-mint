//! dj_mint: Rust row -> Django model instance hydration (prototype).
//!
//! Every entry point takes a list of rows (tuples, or lists which are copied to tuples) and a
//! per-column conversion plan, and builds instances the way `Model.from_db` ends up doing it for
//! a model with no custom __init__/from_db/init-signal listeners:
//!
//!   obj = model.__new__(model)           (PyType_GenericNew, no __init__)
//!   obj.__dict__[attname] = value        (one PyDict_SetItem per column, interned keys)
//!   obj._state = <ModelState copy>       (fresh ModelState whose __dict__ is a copy of state_proto)
//!
//! The Python side decides eligibility; this module only validates that the specs it is handed
//! are internally consistent (column indexes in range, helper indexes valid, ...), up front,
//! before any row is touched.

use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::ffi;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple, PyType};
use std::ptr;

// ---------------------------------------------------------------------------
// Small safe wrappers around the raw CPython calls.
// ---------------------------------------------------------------------------

/// `d[k] = v` without pyo3's generic conversion machinery (this is the per-cell hot path).
#[inline]
/// PyDict::new presized to `n` entries: dicts filled all at once (values()
/// rows, serialize dicts, JSON objects) skip the growth-resize pass.
/// (_PyDict_NewPresized is private but stable since 3.5; there's no public
/// presize API.)
fn dict_new(py: Python<'_>, n: usize) -> PyResult<Bound<'_, PyDict>> {
    unsafe {
        Bound::from_owned_ptr_or_err(py, ffi::_PyDict_NewPresized(n as ffi::Py_ssize_t))?
            .cast_into::<PyDict>()
            .map_err(|e| e.into())
    }
}

fn dict_set<T>(d: &Bound<'_, PyDict>, k: &Bound<'_, PyString>, v: &Bound<'_, T>) -> PyResult<()> {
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
fn new_instance<'py>(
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
fn cell<'a, 'py>(row: &'a Bound<'py, PyTuple>, i: usize) -> Borrowed<'a, 'py, PyAny> {
    assert!(
        i < row.len(),
        "column {i} out of range for row of {}",
        row.len()
    );
    // SAFETY: bounds checked above, and tuples are immutable, so the item stays alive for as
    // long as `row` does.
    unsafe { row.get_borrowed_item_unchecked(i) }
}

/// A row as a tuple with at least `min_width` items. List rows are copied: helpers run
/// arbitrary Python code mid-row, which could otherwise resize a list under us.
fn row_tuple(row: Bound<'_, PyAny>, min_width: usize) -> PyResult<Bound<'_, PyTuple>> {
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
fn intern<'py>(s: &Bound<'py, PyString>) -> Bound<'py, PyString> {
    let mut p = s.clone().into_ptr();
    // SAFETY: `p` is an owned reference to a str. PyUnicode_InternInPlace either leaves it alone
    // or swaps in the interned equivalent, releasing the old reference; either way `p` ends up
    // as an owned reference to a str.
    unsafe {
        ffi::PyUnicode_InternInPlace(&mut p);
        Bound::from_owned_ptr(s.py(), p).cast_into_unchecked()
    }
}

fn intern_all(names: &[Bound<'_, PyString>]) -> Vec<Py<PyString>> {
    names.iter().map(|s| intern(s).unbind()).collect()
}

fn check_cols(cols: &[usize], ncols: usize) -> PyResult<()> {
    match cols.iter().find(|&&c| c >= ncols) {
        Some(bad) => Err(PyValueError::new_err(format!(
            "column index {bad} out of range for {ncols} columns"
        ))),
        None => Ok(()),
    }
}

/// Absolute row column of a related node's pk (the NULL existence check).
fn pk_col(cols: &[usize], pk_pos: isize) -> PyResult<usize> {
    usize::try_from(pk_pos)
        .ok()
        .and_then(|p| cols.get(p).copied())
        .ok_or_else(|| PyValueError::new_err(format!("pk_pos {pk_pos} out of range")))
}

// ---------------------------------------------------------------------------
// Per-column conversion plan.
//
// Encoded on the Python side as ints (see dj_mint.conversion):
//   0 = pass through, 2 = int -> bool,
//   >=3 = apply helpers[op - 3] (the real Django converter(s)),
//   <0  = parse JSON natively, else apply helpers[-op - 1].
// ---------------------------------------------------------------------------

/// A Python-side conversion: a callable taking the value, or Django's
/// `(converters, expression, connection)`, applied in order like apply_converters(). The tuple
/// form saves a Python frame per cell.
enum Helper<'py> {
    Callable(Bound<'py, PyAny>),
    Converters {
        convs: Vec<Bound<'py, PyAny>>,
        expression: Bound<'py, PyAny>,
        connection: Bound<'py, PyAny>,
    },
}

impl<'py> Helper<'py> {
    fn parse(helper: Bound<'py, PyAny>) -> PyResult<Self> {
        match helper.cast::<PyTuple>() {
            Ok(t) => {
                let (convs, expression, connection) = t.extract()?;
                Ok(Helper::Converters {
                    convs,
                    expression,
                    connection,
                })
            }
            Err(_) => Ok(Helper::Callable(helper)),
        }
    }

    fn call(&self, v: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        match self {
            Helper::Callable(f) => f.call1((v,)),
            Helper::Converters {
                convs,
                expression,
                connection,
            } => {
                let mut value = v.clone();
                for c in convs {
                    value = c.call1((&value, expression, connection))?;
                }
                Ok(value)
            }
        }
    }
}

enum Op<'py> {
    Pass,
    Bool,
    Call(Helper<'py>),
    Json { fallback: Helper<'py> },
}

impl<'py> Op<'py> {
    fn parse(op: i64, helpers: &Bound<'py, PyList>) -> PyResult<Self> {
        let helper = |idx: i64| {
            let item = usize::try_from(idx)
                .ok()
                .filter(|&i| i < helpers.len())
                .map(|i| helpers.get_item(i))
                .transpose()?
                .ok_or_else(|| {
                    PyValueError::new_err(format!(
                        "op {op} refers to a missing helper ({} given)",
                        helpers.len()
                    ))
                })?;
            Helper::parse(item)
        };
        Ok(match op {
            0 => Op::Pass,
            2 => Op::Bool,
            n if n >= 3 => Op::Call(helper(n - 3)?),
            n if n < 0 => Op::Json {
                fallback: helper(-n - 1)?,
            },
            n => return Err(PyValueError::new_err(format!("unknown op {n}"))),
        })
    }

    fn apply(&self, v: Borrowed<'_, 'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        match self {
            Op::Pass => Ok(v.to_owned()),
            Op::Bool => Ok(int_to_bool(v)),
            Op::Call(helper) => helper.call(&v),
            // JSONField.from_db_value(None) is None; skip the call.
            Op::Json { .. } if v.is_none() => Ok(v.to_owned()),
            Op::Json { fallback } => match native_json(&v)? {
                Some(out) => Ok(out),
                None => fallback.call(&v),
            },
        }
    }
}

/// Mimics convert_booleanfield_value: `bool(v) if v in (1, 0) else v`.
fn int_to_bool<'py>(v: Borrowed<'_, 'py, PyAny>) -> Bound<'py, PyAny> {
    let as_bool = if v.is_instance_of::<PyBool>() {
        None
    } else if let Ok(i) = v.cast::<PyInt>() {
        // Overflow (not 0/1 either way) just passes the value through.
        match i.extract::<i64>() {
            Ok(0) => Some(false),
            Ok(1) => Some(true),
            _ => None,
        }
    } else if let Ok(f) = v.cast::<PyFloat>() {
        let x = f.value();
        (x == 0.0 || x == 1.0).then_some(x == 1.0)
    } else {
        None
    };
    match as_bool {
        Some(b) => PyBool::new(v.py(), b).to_owned().into_any(),
        None => v.to_owned(),
    }
}

/// Native JSON parse of a str/bytes cell. None when the value isn't str/bytes or isn't JSON
/// serde can represent exactly (NaN, lone surrogates, invalid, ...): the caller then defers to
/// the real Django converter.
fn native_json<'py>(v: &Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, PyAny>>> {
    let bytes = if let Ok(s) = v.cast::<PyString>() {
        match s.to_str() {
            Ok(s) => s.as_bytes(),
            Err(_) => return Ok(None), // e.g. lone surrogates
        }
    } else if let Ok(b) = v.cast::<PyBytes>() {
        b.as_bytes()
    } else {
        return Ok(None);
    };
    match serde_json::from_slice::<serde_json::Value>(bytes) {
        Ok(j) => json_to_py(v.py(), &j).map(Some),
        Err(_) => Ok(None),
    }
}

fn json_to_py<'py>(py: Python<'py>, v: &serde_json::Value) -> PyResult<Bound<'py, PyAny>> {
    use serde_json::Value;
    Ok(match v {
        Value::Null => py.None().into_bound(py),
        Value::Bool(b) => PyBool::new(py, *b).to_owned().into_any(),
        Value::Number(n) => {
            // arbitrary_precision keeps the literal; convert it the way json.loads
            // does (int(literal) / float(literal)) so big ints stay exact and
            // floats round identically.
            let lit = n.as_str();
            if let Ok(i) = lit.parse::<i64>() {
                i.into_pyobject(py)?.into_any()
            } else if lit.contains(['.', 'e', 'E']) {
                py.get_type::<PyFloat>().call1((lit,))?
            } else {
                py.get_type::<PyInt>().call1((lit,))?
            }
        }
        Value::String(s) => PyString::new(py, s).into_any(),
        Value::Array(items) => {
            let out = items
                .iter()
                .map(|it| json_to_py(py, it))
                .collect::<PyResult<Vec<_>>>()?;
            PyList::new(py, out)?.into_any()
        }
        Value::Object(map) => {
            let d = dict_new(py, map.len())?;
            for (k, val) in map {
                d.set_item(PyString::new(py, k), json_to_py(py, val)?)?;
            }
            d.into_any()
        }
    })
}

// ---------------------------------------------------------------------------
// Specs. The Python side walks klass_info["related_klass_infos"] the way
// RelatedPopulator does and passes a recursive tuple spec, parsed once per call.
// ---------------------------------------------------------------------------

/// What to do with a related object once built. Encoded as `(kind, payload)`.
#[derive(Default)]
enum Setter {
    /// kind 0
    #[default]
    Noop,
    /// kind 1: target._state.fields_cache[name] = value
    Cache(Py<PyString>),
    /// kind 2: payload(target, value)
    Call(Py<PyAny>),
    /// kind 3: if value: value._state.fields_cache[name] = target
    RemoteCache(Py<PyString>),
    /// kind 4: setattr(value, name, target)
    SetAttr(Py<PyString>),
}

impl FromPyObject<'_> for Setter {
    fn extract_bound(ob: &Bound<'_, PyAny>) -> PyResult<Self> {
        let (kind, payload): (i64, Bound<'_, PyAny>) = ob.extract()?;
        let name = |p: &Bound<'_, PyAny>| -> PyResult<Py<PyString>> {
            Ok(intern(p.cast::<PyString>()?).unbind())
        };
        Ok(match kind {
            0 => Setter::Noop,
            1 => Setter::Cache(name(&payload)?),
            2 => Setter::Call(payload.unbind()),
            3 => Setter::RemoteCache(name(&payload)?),
            4 => Setter::SetAttr(name(&payload)?),
            _ => return Err(PyValueError::new_err(format!("unknown setter kind {kind}"))),
        })
    }
}

/// hydrate_tree node as passed from Python, a 10-tuple. The root's pk_pos is -1 and its setters
/// are (0, None). Shape errors raise TypeError naming the field.
#[derive(FromPyObject)]
struct RawModelNode<'py> {
    #[pyo3(item(0))]
    model: Bound<'py, PyType>,
    #[pyo3(item(1))]
    attnames: Vec<Bound<'py, PyString>>,
    /// Absolute row indexes, parallel to attnames.
    #[pyo3(item(2))]
    cols: Vec<usize>,
    /// Index into cols of the pk used for the NULL existence check; -1 for the root.
    #[pyo3(item(3))]
    pk_pos: isize,
    #[pyo3(item(4))]
    children: Vec<RawModelNode<'py>>,
    #[pyo3(item(5))]
    local: Setter,
    #[pyo3(item(6))]
    remote: Setter,
    #[pyo3(item(7))]
    state_cls: Bound<'py, PyType>,
    #[pyo3(item(8))]
    state_proto: Bound<'py, PyDict>,
    /// (name, col) pairs from compiler.annotation_col_map.
    #[pyo3(item(9))]
    extras: Vec<(Bound<'py, PyString>, usize)>,
}

struct ModelNode {
    model: Py<PyType>,
    keys: Vec<Py<PyString>>,
    cols: Vec<usize>,
    state_cls: Py<PyType>,
    state_proto: Py<PyDict>,
    // Applied with setattr after _state, exactly like ModelIterable's annotation loop.
    extras: Vec<(Py<PyString>, usize)>,
    children: Vec<Related>,
}

struct Related {
    node: ModelNode,
    pk_col: usize,
    local: Setter,
    remote: Setter,
}

impl ModelNode {
    /// Validates every column index against `ncols`. The node's own pk_pos and setters are
    /// ignored here: they only mean something to the parent (see Related::parse).
    fn parse(raw: RawModelNode<'_>, ncols: usize) -> PyResult<Self> {
        if raw.cols.len() != raw.attnames.len() {
            return Err(PyValueError::new_err("attnames/cols length mismatch"));
        }
        check_cols(&raw.cols, ncols)?;
        let extra_cols: Vec<usize> = raw.extras.iter().map(|&(_, c)| c).collect();
        check_cols(&extra_cols, ncols)?;
        Ok(ModelNode {
            model: raw.model.unbind(),
            keys: intern_all(&raw.attnames),
            cols: raw.cols,
            state_cls: raw.state_cls.unbind(),
            state_proto: raw.state_proto.unbind(),
            extras: raw
                .extras
                .iter()
                .map(|(name, col)| (intern(name).unbind(), *col))
                .collect(),
            children: raw
                .children
                .into_iter()
                .map(|c| Related::parse(c, ncols))
                .collect::<PyResult<_>>()?,
        })
    }
}

impl Related {
    fn parse(mut raw: RawModelNode<'_>, ncols: usize) -> PyResult<Self> {
        let pk_col = pk_col(&raw.cols, raw.pk_pos)?;
        let local = std::mem::take(&mut raw.local);
        let remote = std::mem::take(&mut raw.remote);
        Ok(Related {
            node: ModelNode::parse(raw, ncols)?,
            pk_col,
            local,
            remote,
        })
    }
}

/// serialize_tree node as passed from Python: (out_keys, cols, pk_pos, children), with
/// children = ((child_key, node), ...).
#[derive(FromPyObject)]
struct RawSerNode<'py> {
    #[pyo3(item(0))]
    keys: Vec<Bound<'py, PyString>>,
    #[pyo3(item(1))]
    cols: Vec<usize>,
    #[pyo3(item(2))]
    pk_pos: isize,
    #[pyo3(item(3))]
    children: Vec<(Bound<'py, PyString>, RawSerNode<'py>)>,
}

struct SerNode {
    keys: Vec<Py<PyString>>,
    cols: Vec<usize>,
    /// (dict key, pk column for the NULL check, node)
    children: Vec<(Py<PyString>, usize, SerNode)>,
}

impl SerNode {
    /// Validates every column index against `ncols`; pk_pos is checked by the parent.
    fn parse(raw: RawSerNode<'_>, ncols: usize) -> PyResult<Self> {
        if raw.cols.len() != raw.keys.len() {
            return Err(PyValueError::new_err("keys/cols length mismatch"));
        }
        check_cols(&raw.cols, ncols)?;
        Ok(SerNode {
            keys: intern_all(&raw.keys),
            children: raw
                .children
                .into_iter()
                .map(|(name, c)| {
                    let pk_col = pk_col(&c.cols, c.pk_pos)?;
                    Ok((intern(&name).unbind(), pk_col, SerNode::parse(c, ncols)?))
                })
                .collect::<PyResult<_>>()?,
            cols: raw.cols,
        })
    }
}

// ---------------------------------------------------------------------------
// Builders. Ctx holds the per-call constants every row needs.
// ---------------------------------------------------------------------------

struct Ctx<'py> {
    py: Python<'py>,
    ops: Vec<Op<'py>>,
    all_pass: bool,
    empty: Bound<'py, PyTuple>,
    state_key: Bound<'py, PyString>,
    fields_cache_key: Bound<'py, PyString>,
}

impl<'py> Ctx<'py> {
    fn new(py: Python<'py>, ops: &[i64], helpers: &Bound<'py, PyList>) -> PyResult<Self> {
        Ok(Ctx {
            py,
            ops: ops
                .iter()
                .map(|&op| Op::parse(op, helpers))
                .collect::<PyResult<_>>()?,
            all_pass: ops.iter().all(|&op| op == 0), // 0 = pass through
            empty: PyTuple::empty(py),
            state_key: pyo3::intern!(py, "_state").clone(),
            fields_cache_key: pyo3::intern!(py, "fields_cache").clone(),
        })
    }

    /// `d[k] = convert(row[col])`, skipping the extra reference for pass-through columns.
    #[inline]
    fn set_converted(
        &self,
        d: &Bound<'py, PyDict>,
        k: &Bound<'py, PyString>,
        row: &Bound<'py, PyTuple>,
        col: usize,
    ) -> PyResult<()> {
        let v = cell(row, col);
        match &self.ops[col] {
            Op::Pass => dict_set(d, k, &v),
            op => dict_set(d, k, &op.apply(v)?),
        }
    }

    fn build_obj(
        &self,
        node: &ModelNode,
        row: &Bound<'py, PyTuple>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let (obj, d) = new_instance(node.model.bind(self.py), &self.empty)?;
        for (k, &col) in node.keys.iter().zip(&node.cols) {
            self.set_converted(&d, k.bind(self.py), row, col)?;
        }
        // Merge into the state's own dict (like from_db's
        // new_state.__dict__.update(state)): GenericSetDict doesn't
        // populate 3.13's inline values, so attribute reads miss them.
        let (st, sd) = new_instance(node.state_cls.bind(self.py), &self.empty)?;
        sd.update(node.state_proto.bind(self.py).as_mapping())?;
        dict_set(&d, &self.state_key, &st)?;

        for (name, col) in &node.extras {
            obj.setattr(name.bind(self.py), self.ops[*col].apply(cell(row, *col))?)?;
        }
        for rel in &node.children {
            self.populate(rel, row, &obj)?;
        }
        Ok(obj)
    }

    fn populate(
        &self,
        rel: &Related,
        row: &Bound<'py, PyTuple>,
        from_obj: &Bound<'py, PyAny>,
    ) -> PyResult<()> {
        let obj = if cell(row, rel.pk_col).is_none() {
            None
        } else {
            Some(self.build_obj(&rel.node, row)?)
        };
        let none = self.py.None().into_bound(self.py);
        self.apply_setter(&rel.local, from_obj, obj.as_ref().unwrap_or(&none))?;
        if let Some(o) = &obj {
            self.apply_setter(&rel.remote, o, from_obj)?;
        }
        Ok(())
    }

    fn apply_setter(
        &self,
        s: &Setter,
        target: &Bound<'py, PyAny>,
        value: &Bound<'py, PyAny>,
    ) -> PyResult<()> {
        let cache_of = |o: &Bound<'py, PyAny>| -> PyResult<Bound<'py, PyDict>> {
            Ok(o.getattr(&self.state_key)?
                .getattr(&self.fields_cache_key)?
                .cast_into::<PyDict>()?)
        };
        match s {
            Setter::Noop => Ok(()),
            Setter::Cache(name) => cache_of(target)?.set_item(name.bind(self.py), value),
            Setter::Call(f) => f.bind(self.py).call1((target, value)).map(drop),
            Setter::RemoteCache(_) if !value.is_truthy()? => Ok(()),
            Setter::RemoteCache(name) => cache_of(value)?.set_item(name.bind(self.py), target),
            Setter::SetAttr(name) => value.setattr(name.bind(self.py), target),
        }
    }

    /// One convert_rows output row (see RowKind).
    fn emit_row(
        &self,
        kind: &RowKind,
        keys: &[Py<PyString>],
        row: &Bound<'py, PyTuple>,
    ) -> PyResult<Bound<'py, PyAny>> {
        Ok(match kind {
            RowKind::Dict => {
                let d = dict_new(self.py, keys.len())?;
                for (col, k) in keys.iter().enumerate() {
                    self.set_converted(&d, k.bind(self.py), row, col)?;
                }
                d.into_any()
            }
            // Like results_iter(tuple_expected=True): converters apply to
            // the first ops.len() columns, any trailing ones pass through.
            // All-PASS plans emit the row itself - stock's `tuple(row)` is a
            // no-op for tuple rows, so allocating a copy is pure loss.
            RowKind::Tuple if self.all_pass => row.to_owned().into_any(),
            RowKind::Tuple => {
                let vals = (0..row.len())
                    .map(|i| match self.ops.get(i) {
                        Some(op) => op.apply(cell(row, i)),
                        None => Ok(cell(row, i).to_owned()),
                    })
                    .collect::<PyResult<Vec<_>>>()?;
                PyTuple::new(self.py, vals)?.into_any()
            }
            RowKind::Scalar => self.ops[0].apply(cell(row, 0))?,
        })
    }

    fn emit_dict(&self, node: &SerNode, row: &Bound<'py, PyTuple>) -> PyResult<Bound<'py, PyDict>> {
        let d = dict_new(self.py, node.keys.len() + node.children.len())?;
        for (k, &col) in node.keys.iter().zip(&node.cols) {
            self.set_converted(&d, k.bind(self.py), row, col)?;
        }
        for (name, pk_col, child) in &node.children {
            if cell(row, *pk_col).is_none() {
                dict_set(&d, name.bind(self.py), &self.py.None().into_bound(self.py))?;
            } else {
                dict_set(&d, name.bind(self.py), &self.emit_dict(child, row)?)?;
            }
        }
        Ok(d)
    }
}

// ---------------------------------------------------------------------------
// Entry points.
// ---------------------------------------------------------------------------

/// Hydrate already-converted rows; every row must have exactly len(attnames) values.
#[pyfunction]
fn hydrate<'py>(
    py: Python<'py>,
    model: Bound<'py, PyType>,
    attnames: Vec<Bound<'py, PyString>>,
    rows: &Bound<'py, PyList>,
    state_cls: Bound<'py, PyType>,
    state_proto: Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyList>> {
    let ncols = attnames.len();
    let ctx = Ctx::new(py, &vec![0; ncols], &PyList::empty(py))?;
    let node = ModelNode {
        model: model.unbind(),
        keys: intern_all(&attnames),
        cols: (0..ncols).collect(),
        state_cls: state_cls.unbind(),
        state_proto: state_proto.unbind(),
        extras: Vec::new(),
        children: Vec::new(),
    };
    let objs = rows
        .iter()
        .map(|row| {
            let row = row_tuple(row, ncols)?;
            if row.len() != ncols {
                return Err(PyValueError::new_err(format!(
                    "row has {} values, expected {ncols}",
                    row.len()
                )));
            }
            ctx.build_obj(&node, &row)
        })
        .collect::<PyResult<Vec<_>>>()?;
    PyList::new(py, objs)
}

/// A ModelSpec already parsed and column-validated for a given ncols. The
/// Python plan caches hold one per query layout, so repeated fetches borrow
/// the tree instead of re-parsing the spec tuple.
#[pyclass(frozen)]
struct ParsedModelSpec {
    node: ModelNode,
}

#[pymethods]
impl ParsedModelSpec {
    /// The root node's column names (the model's attnames), for inspection.
    #[getter]
    fn attnames<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyTuple>> {
        PyTuple::new(py, self.node.keys.iter().map(|k| k.bind(py)))
    }
}

/// Parse + validate a ModelSpec tuple into a reusable ParsedModelSpec.
#[pyfunction]
fn parse_spec(root_spec: RawModelNode<'_>, ncols: usize) -> PyResult<ParsedModelSpec> {
    Ok(ParsedModelSpec {
        node: ModelNode::parse(root_spec, ncols)?,
    })
}

/// The spec argument to hydrate_tree()/fetch_hydrate(): either a
/// ParsedModelSpec (borrowed, no parse) or a spec tuple (parsed per call).
enum SpecNode<'a> {
    Parsed(PyRef<'a, ParsedModelSpec>),
    Owned(ModelNode),
}

impl SpecNode<'_> {
    fn node(&self) -> &ModelNode {
        match self {
            Self::Parsed(p) => &p.node,
            Self::Owned(n) => n,
        }
    }
}

fn spec_node<'a>(ob: &'a Bound<'a, PyAny>, ncols: usize) -> PyResult<SpecNode<'a>> {
    match ob.cast::<ParsedModelSpec>() {
        Ok(h) => Ok(SpecNode::Parsed(h.borrow())),
        Err(_) => Ok(SpecNode::Owned(ModelNode::parse(ob.extract()?, ncols)?)),
    }
}

/// Hydrate RAW driver rows for a select_related() column layout, applying the op plan.
#[pyfunction]
fn hydrate_tree<'py>(
    py: Python<'py>,
    root_spec: Bound<'py, PyAny>,
    rows: &Bound<'py, PyList>,
    ops: Vec<i64>,
    helpers: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let ctx = Ctx::new(py, &ops, helpers)?;
    let root = spec_node(&root_spec, ops.len())?;
    let objs = rows
        .iter()
        .map(|row| ctx.build_obj(root.node(), &row_tuple(row, ops.len())?))
        .collect::<PyResult<Vec<_>>>()?;
    PyList::new(py, objs)
}

/// values() / values_list() / values_list(flat=True) output shape.
enum RowKind {
    Dict,
    Tuple,
    Scalar,
}

impl TryFrom<u8> for RowKind {
    type Error = PyErr;
    fn try_from(kind: u8) -> PyResult<Self> {
        match kind {
            0 => Ok(RowKind::Dict),
            1 => Ok(RowKind::Tuple),
            2 => Ok(RowKind::Scalar),
            _ => Err(PyValueError::new_err(format!("unknown kind {kind}"))),
        }
    }
}

/// values()/values_list() emission from RAW rows: kind 0 = dict per row (keys[i] -> converted
/// value), 1 = tuple per row, 2 = scalar per row (first column only).
#[pyfunction]
fn convert_rows<'py>(
    py: Python<'py>,
    kind: u8,
    keys: Vec<Bound<'py, PyString>>,
    rows: &Bound<'py, PyList>,
    ops: Vec<i64>,
    helpers: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let kind = RowKind::try_from(kind)?;
    let needed = match kind {
        RowKind::Dict => keys.len(),
        RowKind::Tuple => ops.len(),
        RowKind::Scalar => 1,
    };
    if ops.len() < needed {
        return Err(PyValueError::new_err(format!(
            "ops has {} entries, need at least {needed}",
            ops.len()
        )));
    }
    let ctx = Ctx::new(py, &ops, helpers)?;
    let keys = match kind {
        RowKind::Dict => intern_all(&keys),
        _ => Vec::new(),
    };
    let out = rows
        .iter()
        .map(|row| ctx.emit_row(&kind, &keys, &row_tuple(row, ops.len())?))
        .collect::<PyResult<Vec<_>>>()?;
    PyList::new(py, out)
}

// ---------------------------------------------------------------------------
// Fetch: the cursor_iter() loop in Rust, feeding the builders directly so rows
// never pass through a Python generator.
// ---------------------------------------------------------------------------

/// The cursor side of a fetch call: `(cursor, chunk_size, sentinel, col_count)`,
/// matching execute_compiled()'s arguments.
struct Fetch<'py> {
    cursor: Bound<'py, PyAny>,
    chunk_size: usize,
    sentinel: Bound<'py, PyAny>,
    col_count: Option<usize>,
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
fn fetch_rows<'py>(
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
fn fetch_hydrate<'py>(
    py: Python<'py>,
    root_spec: Bound<'py, PyAny>,
    ops: Vec<i64>,
    helpers: &Bound<'py, PyList>,
    fetch: Fetch<'py>,
) -> PyResult<Bound<'py, PyList>> {
    let ctx = Ctx::new(py, &ops, helpers)?;
    let root = spec_node(&root_spec, ops.len())?;
    let out = PyList::empty(py);
    fetch_rows(&fetch, |row| {
        out.append(ctx.build_obj(root.node(), &row_tuple(row, ops.len())?)?)
    })?;
    Ok(out)
}

/// fetch + convert_rows for the non-chunked read path.
#[pyfunction]
fn fetch_convert<'py>(
    py: Python<'py>,
    kind: u8,
    keys: Vec<Bound<'py, PyString>>,
    ops: Vec<i64>,
    helpers: &Bound<'py, PyList>,
    fetch: Fetch<'py>,
) -> PyResult<Bound<'py, PyList>> {
    let kind = RowKind::try_from(kind)?;
    let needed = match kind {
        RowKind::Dict => keys.len(),
        RowKind::Tuple => ops.len(),
        RowKind::Scalar => 1,
    };
    if ops.len() < needed {
        return Err(PyValueError::new_err(format!(
            "ops has {} entries, need at least {needed}",
            ops.len()
        )));
    }
    let ctx = Ctx::new(py, &ops, helpers)?;
    let keys = match kind {
        RowKind::Dict => intern_all(&keys),
        _ => Vec::new(),
    };
    let out = PyList::empty(py);
    fetch_rows(&fetch, |row| {
        out.append(ctx.emit_row(&kind, &keys, &row_tuple(row, ops.len())?)?)
    })?;
    Ok(out)
}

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
struct RowIter {
    cursor: Py<PyAny>,
    chunk_size: usize,
    sentinel: Py<PyAny>,
    col_count: Option<usize>,
    ops: Vec<i64>,
    helpers: Py<PyList>,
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
    fn new(fetch: Fetch, ops: Vec<i64>, helpers: Bound<PyList>, emit: Emit) -> Self {
        RowIter {
            cursor: fetch.cursor.unbind(),
            chunk_size: fetch.chunk_size,
            sentinel: fetch.sentinel.unbind(),
            col_count: fetch.col_count,
            ops,
            helpers: helpers.unbind(),
            emit,
            buf: std::collections::VecDeque::new(),
            done: false,
        }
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
            let ctx = Ctx::new(py, &self.ops, self.helpers.bind(py))?;
            for row in rows.try_iter()? {
                let row = row?;
                let row = match self.col_count {
                    Some(n) => row.get_item(pyo3::types::PySlice::new(py, 0, n as isize, 1))?,
                    None => row,
                };
                let row = row_tuple(row, self.ops.len())?;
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
fn hydrate_iter<'py>(
    py: Python<'py>,
    fetch: Fetch<'py>,
    root_spec: Bound<'py, PyAny>,
    ops: Vec<i64>,
    helpers: Bound<'py, PyList>,
) -> PyResult<RowIter> {
    let spec = match root_spec.cast::<ParsedModelSpec>() {
        Ok(h) => h.clone().unbind(),
        Err(_) => Py::new(
            py,
            ParsedModelSpec {
                node: ModelNode::parse(root_spec.extract()?, ops.len())?,
            },
        )?,
    };
    Ok(RowIter::new(fetch, ops, helpers, Emit::Hydrate(spec)))
}

/// convert_iter(fetch, kind, keys, ops, helpers) -> lazy chunked values() iterator.
#[pyfunction]
fn convert_iter<'py>(
    fetch: Fetch<'py>,
    kind: u8,
    keys: Vec<Bound<'py, PyString>>,
    ops: Vec<i64>,
    helpers: Bound<'py, PyList>,
) -> PyResult<RowIter> {
    let kind = RowKind::try_from(kind)?;
    let needed = match kind {
        RowKind::Dict => keys.len(),
        RowKind::Tuple => ops.len(),
        RowKind::Scalar => 1,
    };
    if ops.len() < needed {
        return Err(PyValueError::new_err(format!(
            "ops has {} entries, need at least {needed}",
            ops.len()
        )));
    }
    let keys = match kind {
        RowKind::Dict => intern_all(&keys),
        _ => Vec::new(),
    };
    Ok(RowIter::new(
        fetch,
        ops,
        helpers,
        Emit::Convert { kind, keys },
    ))
}

/// serialize_iter(fetch, spec, ops, helpers) -> lazy chunked serialize iterator.
#[pyfunction]
fn serialize_iter<'py>(
    fetch: Fetch<'py>,
    root_spec: RawSerNode<'py>,
    ops: Vec<i64>,
    helpers: Bound<'py, PyList>,
) -> PyResult<RowIter> {
    let node = SerNode::parse(root_spec, ops.len())?;
    Ok(RowIter::new(fetch, ops, helpers, Emit::Serialize(node)))
}

/// flat_key(compiler, qs, col_type, generation) -> the flat_query_plan() cache
/// key: (model, fetch_mode, per-column attnames-or-None, annotation items,
/// generation). One FFI call instead of ~15 Python attr reads per query.
#[pyfunction]
fn flat_key<'py>(
    py: Python<'py>,
    compiler: &Bound<'py, PyAny>,
    qs: &Bound<'py, PyAny>,
    col_type: &Bound<'py, PyAny>,
    generation: u64,
) -> PyResult<Bound<'py, PyTuple>> {
    let model = compiler
        .getattr(intern!(py, "klass_info"))?
        .get_item(intern!(py, "model"))?;
    let fetch_mode = qs
        .getattr(intern!(py, "_fetch_mode"))
        .unwrap_or_else(|_| py.None().into_bound(py));
    let select = compiler.getattr(intern!(py, "select"))?;
    let n = compiler
        .getattr(intern!(py, "col_count"))?
        .extract::<usize>()?;
    let mut sig = Vec::with_capacity(n);
    for i in 0..n {
        let expr = select.get_item(i)?.get_item(0)?;
        if expr.get_type().is(col_type) {
            sig.push(
                expr.getattr(intern!(py, "target"))?
                    .getattr(intern!(py, "attname"))?,
            );
        } else {
            sig.push(py.None().into_bound(py));
        }
    }
    let annotations = compiler.getattr(intern!(py, "annotation_col_map"))?;
    let ann_items = match annotations.cast::<PyDict>() {
        Ok(d) if !d.is_empty() => PyTuple::new(
            py,
            d.iter()
                .map(|(k, v)| PyTuple::new(py, [k, v]).map(|t| t.into_any()))
                .collect::<PyResult<Vec<_>>>()?,
        )?
        .into_any(),
        _ => PyTuple::empty(py).into_any(),
    };
    PyTuple::new(
        py,
        [
            model,
            fetch_mode,
            PyTuple::new(py, sig)?.into_any(),
            ann_items,
            generation.into_pyobject(py)?.into_any(),
        ],
    )
}

/// fetch + serialize_tree for the non-chunked read path.
#[pyfunction]
fn fetch_serialize<'py>(
    py: Python<'py>,
    root_spec: RawSerNode<'py>,
    ops: Vec<i64>,
    helpers: &Bound<'py, PyList>,
    fetch: Fetch<'py>,
) -> PyResult<Bound<'py, PyList>> {
    let ctx = Ctx::new(py, &ops, helpers)?;
    let root = SerNode::parse(root_spec, ops.len())?;
    let out = PyList::empty(py);
    fetch_rows(&fetch, |row| {
        out.append(ctx.emit_dict(&root, &row_tuple(row, ops.len())?)?)
    })?;
    Ok(out)
}

/// Emit nested dicts straight from RAW rows - the serialize side of hydrate_tree's spec idea,
/// but no model objects are ever built.
#[pyfunction]
fn serialize_tree<'py>(
    py: Python<'py>,
    root_spec: RawSerNode<'py>,
    rows: &Bound<'py, PyList>,
    ops: Vec<i64>,
    helpers: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let ctx = Ctx::new(py, &ops, helpers)?;
    let root = SerNode::parse(root_spec, ops.len())?;
    let out = rows
        .iter()
        .map(|row| ctx.emit_dict(&root, &row_tuple(row, ops.len())?))
        .collect::<PyResult<Vec<_>>>()?;
    PyList::new(py, out)
}

#[pymodule]
fn _djmint(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<ParsedModelSpec>()?;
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

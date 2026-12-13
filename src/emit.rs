//! Row emitters: Ctx holds the per-call constants every row needs, and the
//! entry points emit model instances, values() rows or serialize dicts.

use pyo3::exceptions::PyValueError;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString, PyTuple, PyType};

use crate::convert::{Op, Plan, PlanArg};
use crate::ffi::{cell, dict_new, dict_set, intern_all, new_instance, row_tuple};
use crate::spec::{spec_node, ModelNode, RawSerNode, Related, SerNode, Setter};

// ---------------------------------------------------------------------------
// Builders. Ctx holds the per-call constants every row needs.
// ---------------------------------------------------------------------------

pub(crate) struct Ctx<'a, 'py> {
    py: Python<'py>,
    ops: &'a [Op],
    all_pass: bool,
    empty: Bound<'py, PyTuple>,
    state_key: Bound<'py, PyString>,
    fields_cache_key: Bound<'py, PyString>,
}

impl<'a, 'py> Ctx<'a, 'py> {
    pub(crate) fn new(py: Python<'py>, plan: &'a Plan) -> Self {
        Ctx {
            py,
            ops: &plan.ops,
            all_pass: plan.all_pass,
            empty: PyTuple::empty(py),
            state_key: pyo3::intern!(py, "_state").clone(),
            fields_cache_key: pyo3::intern!(py, "fields_cache").clone(),
        }
    }

    /// `d[k] = convert(row[col])`, skipping the extra reference for pass-through columns.
    #[inline]
    pub(crate) fn set_converted(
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

    pub(crate) fn build_obj(
        &self,
        node: &ModelNode,
        row: &Bound<'py, PyTuple>,
    ) -> PyResult<Bound<'py, PyAny>> {
        Ok(self.build(node, row)?.0)
    }

    /// build_obj(), plus the new instance's state `__dict__` when its `fields_cache` may be
    /// created there directly (see `ModelNode::plain_fields_cache`).
    fn build(
        &self,
        node: &ModelNode,
        row: &Bound<'py, PyTuple>,
    ) -> PyResult<(Bound<'py, PyAny>, Option<Bound<'py, PyDict>>)> {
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
        let sd = node.plain_fields_cache.then_some(sd);
        for rel in &node.children {
            self.populate(rel, row, &obj, sd.as_ref())?;
        }
        Ok((obj, sd))
    }

    fn populate(
        &self,
        rel: &Related,
        row: &Bound<'py, PyTuple>,
        from_obj: &Bound<'py, PyAny>,
        from_sd: Option<&Bound<'py, PyDict>>,
    ) -> PyResult<()> {
        let (obj, sd) = if cell(row, rel.pk_col).is_none() {
            (None, None)
        } else {
            let (o, sd) = self.build(&rel.node, row)?;
            (Some(o), sd)
        };
        let none = self.py.None().into_bound(self.py);
        let value = obj.as_ref().unwrap_or(&none);
        self.apply_setter(&rel.local, (from_obj, from_sd), (value, sd.as_ref()))?;
        if let Some(o) = &obj {
            self.apply_setter(&rel.remote, (o, sd.as_ref()), (from_obj, from_sd))?;
        }
        Ok(())
    }

    /// `o._state.fields_cache`. With the state's `__dict__` at hand (a builder-made instance whose
    /// state class uses Django's descriptor) it is read or created there, exactly as
    /// `ModelStateFieldsCacheDescriptor.__get__` would (`instance.fields_cache = {}`), without
    /// the Python frame.
    fn cache_of(
        &self,
        (o, sd): (&Bound<'py, PyAny>, Option<&Bound<'py, PyDict>>),
    ) -> PyResult<Bound<'py, PyDict>> {
        if let Some(sd) = sd {
            match sd.get_item(&self.fields_cache_key)? {
                Some(fc) => {
                    if let Ok(fc) = fc.cast_into_exact::<PyDict>() {
                        return Ok(fc);
                    }
                }
                None => {
                    let fc = PyDict::new(self.py);
                    sd.set_item(&self.fields_cache_key, &fc)?;
                    return Ok(fc);
                }
            }
        }
        Ok(o.getattr(&self.state_key)?
            .getattr(&self.fields_cache_key)?
            .cast_into::<PyDict>()?)
    }

    fn apply_setter(
        &self,
        s: &Setter,
        target: (&Bound<'py, PyAny>, Option<&Bound<'py, PyDict>>),
        value: (&Bound<'py, PyAny>, Option<&Bound<'py, PyDict>>),
    ) -> PyResult<()> {
        match s {
            Setter::Noop => Ok(()),
            Setter::Cache(name) => self.cache_of(target)?.set_item(name.bind(self.py), value.0),
            Setter::Call(f) => f.bind(self.py).call1((target.0, value.0)).map(drop),
            Setter::RemoteCache(_) if !value.0.is_truthy()? => Ok(()),
            Setter::RemoteCache(name) => {
                self.cache_of(value)?.set_item(name.bind(self.py), target.0)
            }
            Setter::SetAttr(name) => value.0.setattr(name.bind(self.py), target.0),
        }
    }

    /// One convert_rows output row (see RowKind).
    pub(crate) fn emit_row(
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

    pub(crate) fn emit_dict(
        &self,
        node: &SerNode,
        row: &Bound<'py, PyTuple>,
    ) -> PyResult<Bound<'py, PyDict>> {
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
pub(crate) fn hydrate<'py>(
    py: Python<'py>,
    model: Bound<'py, PyType>,
    attnames: Vec<Bound<'py, PyString>>,
    rows: &Bound<'py, PyList>,
    state_cls: Bound<'py, PyType>,
    state_proto: Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyList>> {
    let ncols = attnames.len();
    let plan = Plan::parse(&vec![0; ncols], &PyList::empty(py))?;
    let ctx = Ctx::new(py, &plan);
    let node = ModelNode {
        model: model.unbind(),
        keys: intern_all(&attnames),
        cols: (0..ncols).collect(),
        state_cls: state_cls.unbind(),
        plain_fields_cache: false, // no children: no setter reads fields_cache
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
/// Hydrate RAW driver rows for a select_related() column layout, applying the op plan.
#[pyfunction]
pub(crate) fn hydrate_tree<'py>(
    py: Python<'py>,
    root_spec: Bound<'py, PyAny>,
    rows: &Bound<'py, PyList>,
    ops: &Bound<'py, PyAny>,
    helpers: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let plan = PlanArg::from_py(ops, helpers)?;
    let ncols = plan.plan().ops.len();
    let ctx = Ctx::new(py, plan.plan());
    let root = spec_node(&root_spec, ncols)?;
    let objs = rows
        .iter()
        .map(|row| ctx.build_obj(root.node(), &row_tuple(row, ncols)?))
        .collect::<PyResult<Vec<_>>>()?;
    PyList::new(py, objs)
}

/// values() / values_list() / values_list(flat=True) output shape.
pub(crate) enum RowKind {
    Dict,
    Tuple,
    Scalar,
}

/// The plan must cover every column the output shape reads (shared by convert_rows and the
/// fetch/iter variants).
pub(crate) fn check_kind_width(kind: &RowKind, nkeys: usize, ncols: usize) -> PyResult<()> {
    let needed = match kind {
        RowKind::Dict => nkeys,
        RowKind::Tuple => ncols,
        RowKind::Scalar => 1,
    };
    if ncols < needed {
        return Err(PyValueError::new_err(format!(
            "ops has {ncols} entries, need at least {needed}"
        )));
    }
    Ok(())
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
pub(crate) fn convert_rows<'py>(
    py: Python<'py>,
    kind: u8,
    keys: Vec<Bound<'py, PyString>>,
    rows: &Bound<'py, PyList>,
    ops: &Bound<'py, PyAny>,
    helpers: &Bound<'py, PyList>,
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
    let out = rows
        .iter()
        .map(|row| ctx.emit_row(&kind, &keys, &row_tuple(row, ncols)?))
        .collect::<PyResult<Vec<_>>>()?;
    PyList::new(py, out)
}

/// flat_key(compiler, qs, col_type, generation) -> the flat_query_plan() cache
/// key: (model, fetch_mode, per-column attnames-or-None, annotation items,
/// generation). One FFI call instead of ~15 Python attr reads per query.
#[pyfunction]
pub(crate) fn flat_key<'py>(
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
/// Emit nested dicts straight from RAW rows - the serialize side of hydrate_tree's spec idea,
/// but no model objects are ever built.
#[pyfunction]
pub(crate) fn serialize_tree<'py>(
    py: Python<'py>,
    root_spec: RawSerNode<'py>,
    rows: &Bound<'py, PyList>,
    ops: &Bound<'py, PyAny>,
    helpers: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let plan = PlanArg::from_py(ops, helpers)?;
    let ncols = plan.plan().ops.len();
    let ctx = Ctx::new(py, plan.plan());
    let root = SerNode::parse(root_spec, ncols)?;
    let out = rows
        .iter()
        .map(|row| ctx.emit_dict(&root, &row_tuple(row, ncols)?))
        .collect::<PyResult<Vec<_>>>()?;
    PyList::new(py, out)
}

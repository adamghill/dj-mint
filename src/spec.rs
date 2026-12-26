//! Specs: the Python side walks klass_info["related_klass_infos"] the way
//! RelatedPopulator does and passes recursive tuple specs, parsed once
//! per call (or once per plan, behind ParsedModelSpec).

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyString, PyTuple, PyType};

use crate::ffi::{check_cols, intern, intern_all, pk_col};

// ---------------------------------------------------------------------------
// Specs. The Python side walks klass_info["related_klass_infos"] the way
// RelatedPopulator does and passes a recursive tuple spec, parsed once per call.
// ---------------------------------------------------------------------------

/// What to do with a related object once built. Encoded as `(kind, payload)`.
#[derive(Default)]
pub(crate) enum Setter {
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

impl FromPyObject<'_, '_> for Setter {
    type Error = PyErr;

    fn extract(ob: Borrowed<'_, '_, PyAny>) -> PyResult<Self> {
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
pub(crate) struct RawModelNode<'py> {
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

pub(crate) struct ModelNode {
    pub(crate) model: Py<PyType>,
    pub(crate) keys: Vec<Py<PyString>>,
    pub(crate) cols: Vec<usize>,
    pub(crate) state_cls: Py<PyType>,
    /// The state class reads `fields_cache` through Django's own
    /// `ModelStateFieldsCacheDescriptor` (`ModelState` itself, or a subclass that doesn't
    /// override it): the builders may then create the dict in the state's `__dict__` directly,
    /// which is all that descriptor does.
    pub(crate) plain_fields_cache: bool,
    pub(crate) state_proto: Py<PyDict>,
    // Applied with setattr after _state, exactly like ModelIterable's annotation loop.
    pub(crate) extras: Vec<(Py<PyString>, usize)>,
    pub(crate) children: Vec<Related>,
}

pub(crate) struct Related {
    pub(crate) node: ModelNode,
    pub(crate) pk_col: usize,
    pub(crate) local: Setter,
    pub(crate) remote: Setter,
}

impl ModelNode {
    /// Validates every column index against `ncols`. The node's own pk_pos and setters are
    /// ignored here: they only mean something to the parent (see Related::parse).
    pub(crate) fn parse(raw: RawModelNode<'_>, ncols: usize) -> PyResult<Self> {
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
            plain_fields_cache: plain_fields_cache(&raw.state_cls),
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

fn plain_fields_cache(state_cls: &Bound<'_, PyType>) -> bool {
    let py = state_cls.py();
    let Ok(descriptor_cls) = py
        .import("django.db.models.base")
        .and_then(|m| m.getattr("ModelStateFieldsCacheDescriptor"))
    else {
        return false;
    };
    // Class attribute access calls __get__(None, cls), which returns the descriptor itself.
    state_cls
        .getattr("fields_cache")
        .is_ok_and(|d| d.get_type().is(&descriptor_cls))
}

impl Related {
    pub(crate) fn parse(mut raw: RawModelNode<'_>, ncols: usize) -> PyResult<Self> {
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
pub(crate) struct RawSerNode<'py> {
    #[pyo3(item(0))]
    keys: Vec<Bound<'py, PyString>>,
    #[pyo3(item(1))]
    cols: Vec<usize>,
    #[pyo3(item(2))]
    pk_pos: isize,
    #[pyo3(item(3))]
    children: Vec<(Bound<'py, PyString>, RawSerNode<'py>)>,
}

pub(crate) struct SerNode {
    pub(crate) keys: Vec<Py<PyString>>,
    pub(crate) cols: Vec<usize>,
    /// (dict key, pk column for the NULL check, node)
    pub(crate) children: Vec<(Py<PyString>, usize, SerNode)>,
}

impl SerNode {
    /// Validates every column index against `ncols`; pk_pos is checked by the parent.
    pub(crate) fn parse(raw: RawSerNode<'_>, ncols: usize) -> PyResult<Self> {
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

/// A ModelSpec already parsed and column-validated for a given ncols. The
/// Python plan caches hold one per query layout, so repeated fetches borrow
/// the tree instead of re-parsing the spec tuple.
#[pyclass(frozen)]
pub(crate) struct ParsedModelSpec {
    pub(crate) node: ModelNode,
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
pub(crate) fn parse_spec(root_spec: RawModelNode<'_>, ncols: usize) -> PyResult<ParsedModelSpec> {
    Ok(ParsedModelSpec {
        node: ModelNode::parse(root_spec, ncols)?,
    })
}

/// The spec argument to hydrate_tree()/fetch_hydrate(): either a
/// ParsedModelSpec (borrowed, no parse) or a spec tuple (parsed per call).
pub(crate) enum SpecNode<'a> {
    Parsed(PyRef<'a, ParsedModelSpec>),
    Owned(ModelNode),
}

impl SpecNode<'_> {
    pub(crate) fn node(&self) -> &ModelNode {
        match self {
            Self::Parsed(p) => &p.node,
            Self::Owned(n) => n,
        }
    }
}

pub(crate) fn spec_node<'a>(ob: &'a Bound<'a, PyAny>, ncols: usize) -> PyResult<SpecNode<'a>> {
    match ob.cast::<ParsedModelSpec>() {
        Ok(h) => Ok(SpecNode::Parsed(h.borrow())),
        Err(_) => Ok(SpecNode::Owned(ModelNode::parse(ob.extract()?, ncols)?)),
    }
}

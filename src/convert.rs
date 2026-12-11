//! Per-column conversion plan: PASS through, int->bool, a Python-side
//! helper, or a native JSON parse with a helper fallback.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyFloat, PyInt, PyList, PyString, PyTuple};

use crate::ffi::dict_new;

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
pub(crate) enum Helper<'py> {
    Callable(Bound<'py, PyAny>),
    Converters {
        convs: Vec<Bound<'py, PyAny>>,
        expression: Bound<'py, PyAny>,
        connection: Bound<'py, PyAny>,
    },
}

impl<'py> Helper<'py> {
    pub(crate) fn parse(helper: Bound<'py, PyAny>) -> PyResult<Self> {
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

    pub(crate) fn call(&self, v: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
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

pub(crate) enum Op<'py> {
    Pass,
    Bool,
    Call(Helper<'py>),
    Json { fallback: Helper<'py> },
}

impl<'py> Op<'py> {
    pub(crate) fn parse(op: i64, helpers: &Bound<'py, PyList>) -> PyResult<Self> {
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

    pub(crate) fn apply(&self, v: Borrowed<'_, 'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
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
